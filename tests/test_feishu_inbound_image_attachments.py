"""Feishu 入站图片：保留可操作资源引用 + 入站下载到工作区（#240）.

事故（#240）：文字 + 图片的 ``post`` 消息里，``tag == "img"`` 被渲染成字面量
``[图片]``，``image_key`` 被丢掉；独立 ``image`` 消息同理（``[图片 / Image]``）。
结果 agent 收到 ``发你一张参考图看看[图片]``，拿不到任何附件 —— 图片永远到不了手。

本文件锁定三件事：

1. **文本层**：``[图片]`` 不再是终点 —— 有合法 key 就渲染可操作引用
   ``[图片 image_key=<key>]``（无 key 时逐字保持旧行为）。
2. **入站下载**：``extract_message`` 按引用调用
   ``GET /im/v1/messages/{message_id}/resources/{image_key}?type=image``，
   把图片落盘到 ``<workspace>/scratch/inbound-attachments/feishu/<message_id>/``，
   并把本地路径以清单块附在消息末尾交给 agent。
3. **失败策略**：下载失败 / 超时 / 超大小上限 / 鉴权失败 **都不能丢消息** ——
   原文 + 引用 + 明确失败原因照样交给 agent；token 绝不进消息。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import ClassVar

import pytest

from shepherd.gateway import feishu_adapter as fa
from shepherd.gateway.feishu_adapter import (
    FeishuAdapter,
    _extract_post_text,
    _extract_text_from_content,
)

# ── 夹具 / 替身 ──────────────────────────────────────────────────────────────


def _make_event(
    *, message_id: str = "om_img_1", message_type: str = "post", content: str = ""
) -> dict:
    return {
        "event": {
            "message": {
                "message_id": message_id,
                "chat_id": "oc_chat1",
                "chat_type": "dm",
                "message_type": message_type,
                "content": content,
                "create_time": "1700000000000",
            },
            "sender": {"sender_id": {"open_id": "ou_user1"}},
        }
    }


def _post_with_image(
    image_key: str = "img_v3_abc", text: str = "发你一张参考图看看"
) -> str:
    return json.dumps(
        {
            "title": "",
            "content": [
                [
                    {"tag": "text", "text": text},
                    {"tag": "img", "image_key": image_key},
                ]
            ],
        }
    )


class _FakeStreamResponse:
    def __init__(self, *, status: int = 200, headers: dict | None = None, chunks=(b"",)):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = list(chunks)

    async def aiter_bytes(self, chunk_size=None):
        for chunk in self._chunks:
            yield chunk


class _HangingResponse(_FakeStreamResponse):
    """吐一个 chunk 后卡住 —— 用来触发下载总超时."""

    async def aiter_bytes(self, chunk_size=None):
        yield b"partial"
        await asyncio.sleep(10)
        yield b"never"


class _StreamContext:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _FakeClient:
    """替身 ``httpx.AsyncClient``：按脚本返回流式响应，记录每次请求."""

    script: ClassVar[list] = []
    calls: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, params=None, headers=None):
        type(self).calls.append(
            {
                "method": method,
                "url": url,
                "params": dict(params or {}),
                "headers": dict(headers or {}),
            }
        )
        return _StreamContext(type(self).script.pop(0))


@pytest.fixture(autouse=True)
def _isolated_workspace(tmp_path, monkeypatch):
    """每个用例一份干净工作区（附件落盘根随 ``SHEPHERD_WORKSPACE`` 走）."""
    ws = tmp_path / "workspace"
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(ws))
    return ws


@pytest.fixture
def offline_download(monkeypatch):
    """离线下载装置：假 token + 替身 HTTP client（不碰真网络）."""

    async def _fake_token(app_id, app_secret):
        return "tok-secret-123"

    monkeypatch.setattr(fa, "_fetch_tenant_token", _fake_token)
    monkeypatch.setattr(fa.httpx, "AsyncClient", _FakeClient)
    _FakeClient.script = []
    _FakeClient.calls = []
    return _FakeClient


def _png_body() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _image_dir(ws: Path, message_id: str) -> Path:
    return ws / "scratch" / "inbound-attachments" / "feishu" / message_id


# ── ① 文本层：可操作资源引用 ────────────────────────────────────────────────


def test_post_img_keeps_actionable_reference():
    """post 的 ``img`` 元素不再只剩 ``[图片]`` —— key 必须留在文本里."""
    payload = json.loads(_post_with_image("img_v3_abc"))
    expected = "发你一张参考图看看[图片 image_key=img_v3_abc]"
    assert _extract_post_text(payload) == expected
    assert _extract_text_from_content(json.dumps(payload), "post") == expected


def test_standalone_image_renders_key_reference():
    content = json.dumps({"image_key": "img_v3_abc"})
    assert _extract_text_from_content(content, "image") == "[图片 image_key=img_v3_abc]"


def test_image_without_valid_key_keeps_legacy_placeholder():
    """无 key / key 形态非法 ⇒ 逐字保持旧占位符（不做可操作引用）."""
    assert _extract_text_from_content(json.dumps({"image_key": ""}), "image") == "[图片 / Image]"
    assert _extract_text_from_content(json.dumps({"text": "参考图"}), "image") == "参考图"
    assert _extract_post_text({"content": [[{"tag": "img"}]]}) == "[图片]"
    assert _extract_post_text({"content": [[{"tag": "img", "image_key": "img]x"}]]}) == "[图片]"


def test_file_audio_media_keep_file_key_and_legacy_text():
    """file/audio/media：加 ``file_key`` 引用；无 key 时文本行为逐字不变."""
    assert _extract_text_from_content(
        json.dumps({"file_key": "file_abc", "file_name": "报告.pdf"}), "file"
    ) == "[文件: 报告.pdf (file_key=file_abc)]"
    assert _extract_text_from_content(
        json.dumps({"file_key": "file_xyz"}), "audio"
    ) == "[语音 (file_key=file_xyz)]"
    assert _extract_text_from_content(
        json.dumps({"file_name": "a.png"}), "media"
    ) == "[媒体: a.png]"
    assert _extract_text_from_content(json.dumps({}), "file") == "[文件]"


# ── ② 入站下载：post / 独立 image / 穿过前缀注入重写 ────────────────────────


def test_post_image_is_downloaded_and_path_surfaced(offline_download, _isolated_workspace):
    body = _png_body()
    offline_download.script = [
        _FakeStreamResponse(
            headers={"content-type": "image/png", "content-length": str(len(body))},
            chunks=[body[:8], body[8:]],
        )
    ]
    raw = _make_event(message_id="om_post_1", message_type="post", content=_post_with_image())
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))

    # 原文与可操作引用都在，不再是孤零零的 [图片]
    assert "发你一张参考图看看[图片 image_key=img_v3_abc]" in msg.content
    # 清单块：本地路径 + 大小
    assert "[入站图片附件 / Inbound image attachments]" in msg.content
    assert "已下载" in msg.content and "img_v3_abc" in msg.content
    expected = _image_dir(_isolated_workspace, "om_post_1") / "img_v3_abc.png"
    assert expected.read_bytes() == body
    assert str(expected) in msg.content
    assert f"({len(body)} B)" in msg.content
    # 请求形状：资源接口 + type=image + Bearer token
    call = offline_download.calls[0]
    assert call["method"] == "GET"
    assert call["url"].endswith("/im/v1/messages/om_post_1/resources/img_v3_abc")
    assert call["params"] == {"type": "image"}
    assert call["headers"]["Authorization"] == "Bearer tok-secret-123"
    # 凭据绝不进 agent 可见消息
    assert "tok-secret-123" not in msg.content


def test_standalone_image_message_is_downloaded(offline_download, _isolated_workspace):
    body = b"\xff\xd8\xff" + b"j" * 16
    offline_download.script = [
        _FakeStreamResponse(headers={"content-type": "image/jpeg"}, chunks=[body])
    ]
    raw = _make_event(
        message_id="om_img_only",
        message_type="image",
        content=json.dumps({"image_key": "img_v3_standalone"}),
    )
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert msg.content.startswith("[图片 image_key=img_v3_standalone]")
    assert "已下载" in msg.content
    expected = _image_dir(_isolated_workspace, "om_img_only") / "img_v3_standalone.jpg"
    assert expected.read_bytes() == body
    assert str(expected) in msg.content


def test_rewritten_text_payload_with_image_marker_still_downloads(
    offline_download, _isolated_workspace
):
    """``_prepend_user_message`` 会把 post 重写成 text —— 引用标记必须活过重写.

    重写后的载荷是 ``{"text": "<注入块>\\n---\\n<原文带标记>"}``；下载器按同一
    正则回读引用，因此这条路径必须照样下载成功。
    """
    offline_download.script = [
        _FakeStreamResponse(headers={"content-type": "image/png"}, chunks=[_png_body()])
    ]
    rewritten = "【注入块】\n---\n发你一张参考图看看[图片 image_key=img_v3_abc]"
    raw = _make_event(
        message_id="om_rewritten",
        message_type="text",
        content=json.dumps({"text": rewritten}),
    )
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert "【注入块】" in msg.content
    assert "已下载" in msg.content
    expected = _image_dir(_isolated_workspace, "om_rewritten") / "img_v3_abc.png"
    assert expected.exists() and str(expected) in msg.content


def test_redelivery_reuses_downloaded_file_without_new_request(
    offline_download, _isolated_workspace
):
    """同一消息重投（硬超时重处理 / 平台重投）⇒ 复用已落盘文件，不重复下载."""
    offline_download.script = [
        _FakeStreamResponse(headers={"content-type": "image/png"}, chunks=[_png_body()])
    ]
    raw = _make_event(message_id="om_replay", message_type="post", content=_post_with_image())
    adapter = FeishuAdapter("cli_x", "secret")
    first = asyncio.run(adapter.extract_message(raw))
    assert "已下载" in first.content
    calls_after_first = len(offline_download.calls)
    # 脚本已空：若还尝试发请求会 IndexError ⇒ 失败会写进清单，断言立刻抓到
    second = asyncio.run(adapter.extract_message(raw))
    assert "已下载" in second.content
    assert "获取失败" not in second.content
    assert len(offline_download.calls) == calls_after_first == 1
    expected = _image_dir(_isolated_workspace, "om_replay") / "img_v3_abc.png"
    assert str(expected) in second.content


# ── ③ 失败策略：消息不丢 / 明确原因 / 不泄露凭据 ────────────────────────────


def test_download_failure_keeps_text_and_reports_reason(offline_download):
    offline_download.script = [
        _FakeStreamResponse(
            status=404,
            headers={"content-type": "application/json"},
            chunks=[b'{"code": 234001, "msg": "resource not found"}'],
        )
    ]
    raw = _make_event(message_id="om_404", message_type="post", content=_post_with_image())
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    # 原文 + 引用还在（整条消息没丢）
    assert "发你一张参考图看看[图片 image_key=img_v3_abc]" in msg.content
    assert "获取失败" in msg.content
    assert "HTTP 404" in msg.content and "code=234001" in msg.content
    assert "resource not found" in msg.content
    assert "tok-secret-123" not in msg.content


def test_token_failure_is_reported_without_dropping_message(monkeypatch):
    async def _boom(app_id, app_secret):
        raise RuntimeError("Feishu auth error: code=10003 msg=invalid app")

    monkeypatch.setattr(fa, "_fetch_tenant_token", _boom)
    raw = _make_event(message_id="om_auth", message_type="post", content=_post_with_image())
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert "发你一张参考图看看[图片 image_key=img_v3_abc]" in msg.content
    assert "获取 tenant_access_token 失败" in msg.content
    assert "code=10003" in msg.content


def test_content_length_over_limit_is_reported_without_writing(
    offline_download, monkeypatch, _isolated_workspace
):
    monkeypatch.setattr(fa, "INBOUND_IMAGE_MAX_BYTES", 1024)
    offline_download.script = [
        _FakeStreamResponse(
            headers={"content-type": "image/png", "content-length": "2048"},
            chunks=[b"x" * 2048],
        )
    ]
    raw = _make_event(message_id="om_big_cl", message_type="post", content=_post_with_image())
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert "获取失败" in msg.content and "超过上限" in msg.content
    assert "发你一张参考图看看" in msg.content
    assert not _image_dir(_isolated_workspace, "om_big_cl").exists()


def test_streamed_overrun_aborts_and_leaves_no_partial(
    offline_download, monkeypatch, _isolated_workspace
):
    """无 content-length 也不能被流式大包打穿：超限即中止 + 清半成品."""
    monkeypatch.setattr(fa, "INBOUND_IMAGE_MAX_BYTES", 16)
    offline_download.script = [
        _FakeStreamResponse(
            headers={"content-type": "image/png"},
            chunks=[b"a" * 16, b"b" * 16],
        )
    ]
    raw = _make_event(message_id="om_big_stream", message_type="post", content=_post_with_image())
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert "获取失败" in msg.content and "超过大小上限" in msg.content
    directory = _image_dir(_isolated_workspace, "om_big_stream")
    assert not directory.exists() or list(directory.iterdir()) == []
    assert not list(_isolated_workspace.rglob("*.part"))


def test_download_timeout_is_reported_and_message_kept(
    offline_download, monkeypatch, _isolated_workspace
):
    monkeypatch.setattr(fa, "INBOUND_IMAGE_TIMEOUT_SEC", 0.05)
    offline_download.script = [
        _HangingResponse(headers={"content-type": "image/png"})
    ]
    raw = _make_event(message_id="om_slow", message_type="post", content=_post_with_image())
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert "发你一张参考图看看[图片 image_key=img_v3_abc]" in msg.content
    assert "获取失败" in msg.content and "下载超时" in msg.content
    assert not list(_isolated_workspace.rglob("*.part"))


def test_http_200_non_image_body_is_treated_as_failure(offline_download):
    """200 却回 JSON ⇒ 业务错误被塞进成功码：必须当失败，不能存成 .bin 假图."""
    offline_download.script = [
        _FakeStreamResponse(
            status=200,
            headers={"content-type": "application/json; charset=utf-8"},
            chunks=[b'{"code":230001,"msg":"bad request"}'],
        )
    ]
    raw = _make_event(message_id="om_json", message_type="post", content=_post_with_image())
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert "获取失败" in msg.content
    assert "返回非图片响应" in msg.content and "code=230001" in msg.content


def test_empty_image_body_is_reported_as_failure(offline_download, _isolated_workspace):
    offline_download.script = [
        _FakeStreamResponse(headers={"content-type": "image/png"}, chunks=[b""])
    ]
    raw = _make_event(message_id="om_empty", message_type="post", content=_post_with_image())
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert "获取失败" in msg.content and "空响应" in msg.content
    directory = _image_dir(_isolated_workspace, "om_empty")
    assert not directory.exists() or list(directory.iterdir()) == []


# ── ④ 上限 / 回归：无引用时一字不改 ────────────────────────────────────────


def test_image_count_cap_limits_downloads_and_lists_skipped(
    offline_download, monkeypatch
):
    monkeypatch.setattr(fa, "INBOUND_MAX_IMAGES_PER_MESSAGE", 2)
    offline_download.script = [
        _FakeStreamResponse(headers={"content-type": "image/png"}, chunks=[_png_body()]),
        _FakeStreamResponse(headers={"content-type": "image/png"}, chunks=[_png_body()]),
    ]
    elems = [{"tag": "img", "image_key": f"img_v3_{i}"} for i in range(4)]
    raw = _make_event(
        message_id="om_cap",
        message_type="post",
        content=json.dumps({"content": [elems]}),
    )
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert len(offline_download.calls) == 2
    assert "未下载（单条消息上限 2 张）" in msg.content
    assert "img_v3_2" in msg.content and "img_v3_3" in msg.content
    # 被截断的引用仍在原文里（可操作引用不丢）
    assert "[图片 image_key=img_v3_3]" in msg.content


def test_plain_text_message_gets_no_attachment_block(offline_download):
    raw = _make_event(
        message_id="om_plain", message_type="text", content=json.dumps({"text": "hello"})
    )
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert msg.content == "hello"
    assert offline_download.calls == []


def test_text_only_post_regression(offline_download):
    payload = {"title": "标题", "content": [[{"tag": "text", "text": "正文"}]]}
    raw = _make_event(
        message_id="om_text_post",
        message_type="post",
        content=json.dumps(payload),
    )
    msg = asyncio.run(FeishuAdapter("cli_x", "secret").extract_message(raw))
    assert msg.content == "标题正文"
    assert offline_download.calls == []
