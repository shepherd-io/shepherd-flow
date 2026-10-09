"""飞书投递 HTTP 错误归因测试（docs/contracts/a2a-contract.md §四之二 · 问题 2 的可观测面）.

**事故**：牧笛会话的 ``chat_id``（``dm:shepherd:…``）被 ``GatewayCore`` 拿去做
飞书 ``receive_id``，飞书答 400。日志里只剩

    DeliveryEngine: failed to deliver segment 1/1:
      HTTP error: Client error '400 Bad Request' for url '…/im/v1/messages?receive_id_type=chat_id'

**飞书真正返回的 `code` / `msg` 全被吞了** —— 根因是
``FeishuAdapter.send_message`` 里的 ``resp.raise_for_status()``：httpx 抛出的
异常串只带状态码与 URL，不带响应体。查这个 400 花了两轮。

**本文件**：锁住「非 2xx ⇒ ``SendResult.error`` 必须带上响应体原文」，
同时守住「HTTP 200 + ``code != 0`` 走原分支」与成功路径不回归。
把 ``send_message`` 改回 ``raise_for_status()`` ⇒ 前两个用例必须报红。
"""

from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd.gateway.feishu_adapter as fa  # noqa: E402
from shepherd.gateway.feishu_adapter import FeishuAdapter  # noqa: E402

# 2026-09-20 事故的真实回包（用 muyangren 应用凭据实测复现，见卡片验收②）
BODY_INVALID_RECEIVE_ID = json.dumps(
    {
        "code": 230001,
        "msg": "Your request contains an invalid request parameter, ext=invalid receive_id",
    },
    ensure_ascii=False,
)

FLUTE_CHAT = "dm:shepherd:muyangren:shepherd:agent-b"


class _FakeResp:
    """最小 httpx.Response 替身：只提供 send_message 用到的三个面。"""

    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self._text = text

    @property
    def text(self) -> str:
        return self._text

    def json(self):
        return json.loads(self._text)

    def raise_for_status(self) -> None:
        # HEAD 版行为：httpx 的异常串**只有**状态码与 URL，响应体丢了。
        if self.status_code >= 400:
            raise fa.httpx.HTTPStatusError(
                f"Client error '{self.status_code} Bad Request' for url "
                f"'https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id'",
                request=MagicMock(),
                response=MagicMock(),
            )


class _FakeClient:
    def __init__(self, resp: _FakeResp):
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):  # noqa: ANN001
        return self._resp


def _adapter_with(resp, monkeypatch) -> FeishuAdapter:  # noqa: ANN001 - 任意响应替身
    async def _token(_app_id: str, _app_secret: str) -> str:
        return "t-stub"

    monkeypatch.setattr(fa, "_fetch_tenant_token", _token)
    monkeypatch.setattr(fa.httpx, "AsyncClient", lambda *a, **kw: _FakeClient(resp))
    return FeishuAdapter(app_id="cli_stub", app_secret="sec_stub")


# ── 用例 ────────────────────────────────────────────────────────────────


async def test_http_400_error_carries_feishu_code_and_msg(monkeypatch):
    """事故正题：牧笛通道 id 当 receive_id ⇒ error 里必须能读到 230001 + msg 原文。"""
    adapter = _adapter_with(_FakeResp(400, BODY_INVALID_RECEIVE_ID), monkeypatch)
    res = await adapter.send_message(FLUTE_CHAT, "hi", "text")

    assert res.success is False
    assert "HTTP 400" in (res.error or "")
    assert "230001" in (res.error or ""), f"飞书 code 被吞了：{res.error}"
    assert "invalid receive_id" in (res.error or ""), f"飞书 msg 被吞了：{res.error}"


async def test_http_5xx_error_carries_body(monkeypatch):
    """服务端 5xx 同样要带原文（同样是 raise_for_status 会吞掉的场景）。"""
    adapter = _adapter_with(_FakeResp(503, "upstream is down"), monkeypatch)
    res = await adapter.send_message("oc_TEST_HUMAN_CHAT", "hi", "text")

    assert res.success is False
    assert "HTTP 503" in (res.error or "")
    assert "upstream is down" in (res.error or "")


async def test_api_level_error_branch_unchanged(monkeypatch):
    """HTTP 200 + code != 0 ⇒ 仍走原 code 分支（本次改动不碰这条路径）。"""
    body = json.dumps({"code": 9499, "msg": "invalid post content"}, ensure_ascii=False)
    adapter = _adapter_with(_FakeResp(200, body), monkeypatch)
    res = await adapter.send_message("oc_TEST_HUMAN_CHAT", "hi", "text")

    assert res.success is False
    assert "code=9499" in (res.error or "")


async def test_success_path_unchanged(monkeypatch):
    """正常路径：code=0 ⇒ success，且带上 message_id（无回归）。"""
    body = json.dumps({"code": 0, "msg": "success", "data": {"message_id": "om_stub"}})
    adapter = _adapter_with(_FakeResp(200, body), monkeypatch)
    res = await adapter.send_message("oc_TEST_HUMAN_CHAT", "hi", "text")

    assert res.success is True
    assert res.message_id == "om_stub"


class _NoStatusResp:
    """没有 ``status_code`` 的响应替身（测试替身 / 非 httpx 对象）。

    旧代码的 ``raise_for_status()`` 对这类对象是 no-op ⇒ 直接走 ``code`` 分支。
    新代码必须**同样**放行：``status_code`` 不是真 int 就表示「判不出状态码」，
    不得据此新判一次失败（否则会把大量既有测试替身打成 400）。
    """

    def __init__(self, text: str):
        self._text = text

    @property
    def text(self) -> str:
        return self._text

    def json(self):
        return json.loads(self._text)

    def raise_for_status(self) -> None:
        return None


async def test_unknown_status_object_falls_through_to_api_code_branch(monkeypatch):
    """判不出状态码 ⇒ 走原 code 分支（对既有测试替身零破坏）。"""
    body = json.dumps({"code": 0, "msg": "success", "data": {"message_id": "om_stub"}})
    adapter = _adapter_with(_NoStatusResp(body), monkeypatch)
    res = await adapter.send_message("oc_TEST_HUMAN_CHAT", "hi", "text")

    assert res.success is True
    assert res.message_id == "om_stub"
