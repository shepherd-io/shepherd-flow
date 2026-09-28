"""``FeishuAdapter.list_messages`` —— **只读**读消息能力的判据.

为什么值得有测试：这条能力会被"排障 / 对账 / 客户端那个「已编辑」到底是什么"反复用到，
而它**没有任何写副作用** —— 正是那种"错了也不炸、但结论全歪"的东西：

1. 时间戳**量级归一**（飞书不同接口给秒或毫秒，且都是字符串）⇒ 不归一，比较就全错
2. ``updated`` / ``update_time`` 的**两档表达**要能区分（"确定改写"vs"同秒动过"）
3. 正文提取按 ``msg_type`` 走（text / post / interactive）
4. 分页（``has_more`` + ``page_token``）
5. **失败要出声**：接口返回非 0 ⇒ 必须抛 ``RuntimeError`` 带上原始 code/msg +
   权限提示（诊断工具最怕静默失败）
"""

from __future__ import annotations

import asyncio
import json
from typing import ClassVar

import pytest

from shepherd.gateway import feishu_adapter
from shepherd.gateway.feishu_adapter import (
    FeishuAdapter,
    _normalize_message,
    _to_epoch_seconds,
)

# ── ① 时间戳量级归一 ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1790602722", 1790602722),            # 秒
        ("1790602722000", 1790602722),         # 毫秒 ⇒ 归一到秒
        (1790602722, 1790602722),              # 数字
        ("", 0),
        (None, 0),
        ("not-a-time", 0),
    ],
)
def test_timestamps_are_normalized_to_seconds(raw, expected):
    """飞书给的时间戳量级不一 —— 不按量级归一，后面所有比较都错."""
    assert _to_epoch_seconds(raw) == expected


# ── ② 归一化视图 ────────────────────────────────────────────────────────────


def test_normalize_text_message_keeps_edit_signals():
    """``updated`` / 时间戳 / 正文都要带出来 —— 这是判定"有没有被编辑过"的全部依据."""
    rec = _normalize_message(
        {
            "message_id": "om_x",
            "msg_type": "text",
            "create_time": "1790602722000",
            "update_time": "1790602753000",
            "updated": True,
            "sender": {"sender_type": "app", "id": "cli_x"},
            "body": {"content": json.dumps({"text": "👀 技能: agent-restart"})},
        }
    )
    assert rec["message_id"] == "om_x"
    assert rec["create_time"] == 1790602722 and rec["update_time"] == 1790602753
    assert rec["updated"] is True
    assert rec["update_time"] - rec["create_time"] == 31, "改写跨度 31s 必须保住"
    assert "agent-restart" in rec["text"]
    assert rec["sender_type"] == "app"


def test_normalize_post_message_extracts_text():
    """``post``（富文本）也要能取到文本 —— 结论类消息就是 post."""
    content = json.dumps(
        {"zh_cn": {"content": [[{"tag": "text", "text": "✅ 重启完成"}]]}}
    )
    rec = _normalize_message({"msg_type": "post", "body": {"content": content}})
    assert "重启完成" in rec["text"]


def test_normalize_missing_fields_do_not_explode():
    """字段缺失 ⇒ 给零值，不抛（探针不该被一条脏数据打断）."""
    rec = _normalize_message({})
    assert rec["message_id"] == "" and rec["create_time"] == 0 and rec["text"] == ""
    assert rec["updated"] is False


# ── ③ 分页 ──────────────────────────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeClient:
    """记录每次请求的参数；按脚本依次返回预置响应（模拟翻页）."""

    calls: ClassVar[list[dict]] = []
    payloads: ClassVar[list[dict]] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None, headers=None):
        type(self).calls.append({"url": url, "params": dict(params or {})})
        return _FakeResponse(type(self).payloads.pop(0))


def _page(items, *, has_more=False, page_token=""):
    return {
        "code": 0,
        "msg": "success",
        "data": {"items": items, "has_more": has_more, "page_token": page_token},
    }


def test_list_messages_paginates_and_normalizes(monkeypatch):
    """翻页要把 ``page_token`` 带上，并把两页结果**按序拼起来**."""
    token_calls = []

    async def _fake_token(app_id, app_secret):
        token_calls.append((app_id, app_secret))
        return "t-123"

    monkeypatch.setattr(feishu_adapter, "_fetch_tenant_token", _fake_token)
    monkeypatch.setattr(feishu_adapter.httpx, "AsyncClient", _FakeClient)

    _FakeClient.calls = []
    _FakeClient.payloads = [
        _page([{"message_id": "om_1", "msg_type": "text"}], has_more=True, page_token="p2"),
        _page([{"message_id": "om_2", "msg_type": "text"}], has_more=False),
    ]

    got = asyncio.run(
        FeishuAdapter("cli_x", "secret").list_messages(
            "oc_x", start_time=100, end_time=200, page_size=10, max_pages=3
        )
    )

    assert [r["message_id"] for r in got] == ["om_1", "om_2"]
    assert len(_FakeClient.calls) == 2
    first, second = _FakeClient.calls
    assert first["params"]["container_id_type"] == "chat"
    assert first["params"]["container_id"] == "oc_x"
    assert first["params"]["start_time"] == "100"
    assert first["params"]["end_time"] == "200"
    assert "page_token" not in first["params"], "第一页不该带 page_token"
    assert second["params"]["page_token"] == "p2", "第二页必须带上上一页的 page_token"
    assert token_calls == [("cli_x", "secret")]


def test_list_messages_respects_max_pages(monkeypatch):
    """``max_pages`` 是防手滑的闸：一直 has_more 也只翻这么多."""

    async def _fake_token(app_id, app_secret):
        return "t"

    monkeypatch.setattr(feishu_adapter, "_fetch_tenant_token", _fake_token)
    monkeypatch.setattr(feishu_adapter.httpx, "AsyncClient", _FakeClient)

    _FakeClient.calls = []
    _FakeClient.payloads = [
        _page([{"message_id": f"om_{i}", "msg_type": "text"}], has_more=True, page_token=f"p{i}")
        for i in range(5)
    ]

    got = asyncio.run(
        FeishuAdapter("cli_x", "secret").list_messages("oc_x", max_pages=2)
    )

    assert len(_FakeClient.calls) == 2 and len(got) == 2


# ── ④ 失败必须出声 ──────────────────────────────────────────────────────────


def test_list_messages_raises_with_platform_code(monkeypatch):
    """非 0 ⇒ 抛 ``RuntimeError`` 带原始 code/msg + 权限提示（**不许静默返回空**）."""

    async def _fake_token(app_id, app_secret):
        return "t"

    monkeypatch.setattr(feishu_adapter, "_fetch_tenant_token", _fake_token)
    monkeypatch.setattr(feishu_adapter.httpx, "AsyncClient", _FakeClient)

    _FakeClient.calls = []
    _FakeClient.payloads = [{"code": 99991672, "msg": "Access denied"}]

    with pytest.raises(RuntimeError) as exc:
        asyncio.run(FeishuAdapter("cli_x", "secret").list_messages("oc_x"))

    text = str(exc.value)
    assert "99991672" in text and "Access denied" in text
    assert "im:message:readonly" in text, "要说清该去开哪个权限，别只丢一个码"


def test_list_messages_needs_chat_id():
    with pytest.raises(RuntimeError):
        asyncio.run(FeishuAdapter("cli_x", "secret").list_messages(""))


def test_token_failure_is_reported(monkeypatch):
    """取 token 失败 ⇒ 明说失败原因，不假装"没有消息"."""

    async def _no_token(app_id, app_secret):
        return ""

    monkeypatch.setattr(feishu_adapter, "_fetch_tenant_token", _no_token)
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(FeishuAdapter("cli_x", "secret").list_messages("oc_x"))
    assert "tenant_access_token" in str(exc.value)
