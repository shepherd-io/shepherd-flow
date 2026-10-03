"""牧笛出站失败必须带回**拒绝原文**（出站拒绝原文可见性）。

**事故（2026-10-01 17:36:56 实测原文）**::

    降级投递同样失败 · markdown delivery failed: Client error '400 Bad Request'
    for url 'http://localhost:8765/api/v1/messages/to'

牧笛的拒绝**不是错误码**，而是一句**给发送方模型看的话**（如「收到任务后请用
feedback(有疑问) 或 deliver(交付结果，含失败) 回复」，见 `docs/protocol.md` §6.3）。
`httpx` 的 `resp.raise_for_status()` 只留状态码与 URL ⇒ agent / 运维**看不出
「我违反了哪一条」**，只能反复重试同样的错误。

两条出站路径都要能归因：

- `delivery_channels.FluteTransport.send_text`（投递层 / 通道交付）
- `tools.send_message._send_flute`（工具层 / agent 回话）

把它们改回 `raise_for_status()` / 只回状态码 ⇒ 本文件必须报红。
"""

from __future__ import annotations

import importlib
import io
import json
import logging
import os
import sys
import urllib.error
from unittest.mock import MagicMock

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd.gateway.delivery_channels import ChannelDelivery  # noqa: E402
from shepherd.plugins.platforms.flute.transport import FluteTransport  # noqa: E402

# ⚠️ `shepherd.tools.__init__` 里 `from .send_message import send_message` 会把包属性
#    重绑到**工具 dict** 上 —— `import shepherd.tools.send_message` 拿到的是那个 dict。
#    ⇒ 要真模块必须走 importlib（返回 sys.modules 里的模块对象）。
smt = importlib.import_module("shepherd.tools.send_message")

# ── 牧笛的真实拒绝信封（`spec/protocol.yaml` state_machine.rejection_* 形态）──
REJECTION = {
    "error": "invalid_transition",
    "reason": "收到任务后请用 feedback(有疑问) 或 deliver(交付结果，含失败) 回复",
    "code": "invalid_transition",
    "conversation_id": "conv-deadbeef",
}


class _FakeResp:
    """最小 httpx.Response 替身：status_code / text / json。"""

    def __init__(self, status_code: int, body: str):
        self.status_code = status_code
        self._body = body

    @property
    def text(self) -> str:
        return self._body

    def json(self):
        return json.loads(self._body)

    def raise_for_status(self) -> None:
        # HEAD 版行为：httpx 的异常串**只有**状态码与 URL，响应体丢了。
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"Client error '{self.status_code} Bad Request' for url "
                "'http://localhost:8765/api/v1/messages/to'",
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


@pytest.fixture
def flute_http(monkeypatch):
    """把 httpx.AsyncClient 换成固定响应（FluteTransport 在函数内 ``import httpx``）。"""

    def _install(status: int, body: str) -> _FakeResp:
        resp = _FakeResp(status, body)
        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _FakeClient(resp))
        return resp

    return _install


# ── 用例①②③：投递层 · FluteTransport.send_text ──────────────────────────


async def test_flute_400_carries_the_rejection_reason(flute_http):
    """事故正题：400 + 拒绝信封 ⇒ 异常串里必须能读到牧笛那句「话」。"""
    flute_http(400, json.dumps(REJECTION, ensure_ascii=False))

    with pytest.raises(Exception) as ei:
        await FluteTransport(endpoint="http://flute.test").send_text("peer-b", "hi")

    text = str(ei.value)
    assert "400" in text, f"状态码丢了：{text}"
    assert "feedback(有疑问)" in text, f"拒绝原文被吞了：{text}"
    assert "deliver(交付结果，含失败)" in text, f"拒绝原文被吞了：{text}"
    # 旧行为的症状必须消失：不允许只剩 httpx 的那句裸串
    assert "Client error" not in text or "feedback" in text


async def test_flute_5xx_non_json_body_falls_back_to_raw_text(flute_http):
    """非 JSON 响应体 ⇒ 回落**原始响应体**（绝不退化成只有状态码）。"""
    flute_http(503, "upstream is down")

    with pytest.raises(Exception) as ei:
        await FluteTransport(endpoint="http://flute.test").send_text("peer-b", "hi")

    assert "503" in str(ei.value)
    assert "upstream is down" in str(ei.value)


async def test_flute_success_path_unchanged(flute_http):
    """200 ⇒ 照旧返回解析后的 JSON（无回归）。"""
    flute_http(200, json.dumps({"id": "m-1"}))

    got = await FluteTransport(endpoint="http://flute.test").send_text("peer-b", "hi")

    assert got == {"id": "m-1"}


# ── 用例④：投递层端到端 —— 原因必须进 result.error 与 warning 日志 ─────────


async def test_channel_delivery_records_the_reason(flute_http, caplog):
    """`ChannelDelivery.deliver` 的失败结果与日志都要含拒绝原文（可归因）。"""
    flute_http(400, json.dumps(REJECTION, ensure_ascii=False))

    with caplog.at_level(logging.WARNING, logger="shepherd.gateway.delivery_channels"):
        result = await ChannelDelivery().deliver(
            "flute:peer-b", title="", markdown="hi"
        )

    assert result.ok is False
    assert "feedback(有疑问)" in result.error, f"result.error 丢了原因：{result.error}"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "feedback(有疑问)" in logged, f"日志里没有拒绝原文：{logged!r}"


# ── 用例⑤：工具层 · _send_flute 非 409/404 的失败同样带原文 ────────────────


def _http_error(code: int, body: dict | str) -> urllib.error.HTTPError:
    payload = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return urllib.error.HTTPError(
        "http://localhost:8765/api/v1/messages/to",
        code,
        "Bad Request",
        {},  # type: ignore[arg-type]
        io.BytesIO(payload.encode("utf-8")),
    )


async def test_tool_flute_400_carries_the_rejection_reason(monkeypatch):
    """工具回话：`牧笛发送失败 (400)` 后面必须跟上牧笛那句「话」。"""
    def _boom(*a, **kw):
        raise _http_error(400, REJECTION)

    monkeypatch.setattr(smt.urllib.request, "urlopen", _boom)
    monkeypatch.setattr(smt, "get_origin", lambda: "")

    out = await smt._send_flute("peer-b", "hi", "chat", "")

    assert "400" in out, f"状态码丢了：{out}"
    assert "收到任务后请用 feedback(有疑问)" in out, f"拒绝原文被吞了：{out}"


async def test_tool_flute_400_non_json_body_falls_back(monkeypatch):
    """非 JSON 体 ⇒ 回落原文（不得只回状态码）。"""
    def _boom(*a, **kw):
        raise _http_error(400, "plain bad request")

    monkeypatch.setattr(smt.urllib.request, "urlopen", _boom)
    monkeypatch.setattr(smt, "get_origin", lambda: "")

    out = await smt._send_flute("peer-b", "hi", "chat", "")

    assert "400" in out
    assert "plain bad request" in out
