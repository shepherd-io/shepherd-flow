"""网页端附件代理（设计 §五）· 单测

覆盖卡片 §要做的事 A/B/C 的可断言部分：

1. ``POST /api/im/files``：multipart **原样流式**转给牧笛（边界与字节都不改），
   成功回 ``{file_id, name, mime, size}``；上游 413 ⇒ 本地 413 + 中文「文件超过 25MB」；
   上游 401 ⇒ 本地 401 + ``login_required``（页面据此跳登录，不是提示「未绑定」）
2. ``GET /api/im/files/{file_id}``：200 **流式**透传字节与 ``Content-Type`` /
   ``Content-Disposition`` / 长度；上游 403 ⇒ 本地 403「你没有权限查看这个附件」
3. ``post_message`` 的 ``meta.attachments``：白名单透传（多塞的 ``evil`` 必须被丢、
   ``meta`` 里别的键不转发）；不是数组 / 项没有 ``file_id`` ⇒ 400 且不打扰上游
4. 老消息（没有 ``meta``）读出来是空 ``meta``（向前兼容，前端不必判 ``undefined``）

上传/下载的用例铺**两个真 aiohttp 服务**（假牧笛 + 被测代理）：流式这件事只能在
真 socket 上证明 —— ``make_mocked_request`` 没有 transport，``request.content`` 永远是空的。
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from shepherd.plugins.platforms.web import im
from shepherd.plugins.platforms.web.auth import User
from shepherd.plugins.platforms.web.im import (
    UNBOUND_ERROR,
    attachment_view,
    attachments_of,
    get_file,
    message_view,
    parse_meta_attachments,
    post_file,
    post_message,
)

UID = "HUMANAAAA0000001"
PEER = "AGENTBBBB0000001"
MB = 1024 * 1024


def _run(coro):
    return asyncio.run(coro)


# ── fixtures（与 tests/test_web_im.py 同一套：secrets 目录 + 已绑定用户）──


@pytest.fixture()
def secrets(tmp_path, monkeypatch):
    path = tmp_path / "web-secrets"
    path.mkdir()
    monkeypatch.setenv("WEB_SECRETS_DIR", str(path))
    return path


@pytest.fixture()
def user():
    return User(id=1, username="mumuian", flute_agent=UID, uid=UID)


@pytest.fixture()
def bound(secrets):
    (secrets / "mumuian.json").write_text(
        json.dumps({"device_key": "dk_test_only", "uid": UID}), encoding="utf-8"
    )
    return "dk_test_only"


def _body(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


def _multipart(filename="a.png", mime="image/png", data=b"\x89PNG", field="file"):
    """构造一段浏览器会发的 multipart 体（返回 ``(body, content_type)``）。"""
    boundary = "----webtest" + uuid.uuid4().hex
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return head + data + tail, f"multipart/form-data; boundary={boundary}"


def _proxy_apps(user, *, upload=None, download=None):
    """假牧笛（只挂需要的两条路由）+ 被测代理（真 ``im.register`` + 注入用户）。"""

    @web.middleware
    async def _user_mw(request, handler):
        request["user"] = user
        return await handler(request)

    up_app = web.Application()
    if upload is not None:
        up_app.router.add_post("/api/v1/files", upload)
    if download is not None:
        up_app.router.add_get("/api/v1/files/{file_id}", download)

    proxy_app = web.Application(middlewares=[_user_mw])
    im.register(proxy_app)              # 真注册：路由 + on_shutdown 都跟着走
    return up_app, proxy_app


def _request(method, path, *, user=None, headers=None, **match_info):
    request = make_mocked_request(method, path, headers=headers, match_info=match_info)
    if user is not None:
        request["user"] = user
    return request


# ══════════════════════════════════════════════════════════════════
#  A. 上传代理
# ══════════════════════════════════════════════════════════════════


def test_post_file_streams_multipart_verbatim_and_returns_fields(
    secrets, user, bound, monkeypatch
):
    """上传体**逐字节**到上游（边界不重建），本地只回页面要的字段。"""
    payload = b"\x89PNG\r\n\x1a\n" + b"x" * 4096
    body, content_type = _multipart(filename="截图 1.png", mime="image/png", data=payload)
    seen: dict = {}

    async def _case():
        async def upstream_upload(request):
            seen["content_type"] = request.headers.get("Content-Type")
            seen["auth"] = request.headers.get("Authorization")
            seen["length"] = request.headers.get("Content-Length")
            seen["body"] = await request.read()
            return web.json_response(
                {
                    "file_id": "FILE0001",
                    "name": "截图 1.png",
                    "mime": "image/png",
                    "size": len(payload),
                    "sha256": "deadbeef",
                },
                status=201,
            )

        up_app, proxy_app = _proxy_apps(user, upload=upstream_upload)
        up = TestServer(up_app)
        proxy = TestClient(TestServer(proxy_app))
        await up.start_server()
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", str(up.make_url("")).rstrip("/"))
        await proxy.start_server()
        try:
            response = await proxy.post(
                "/api/im/files", data=body, headers={"Content-Type": content_type}
            )
            assert response.status == 200
            out = await response.json()
            assert out["ok"] is True
            assert out["file_id"] == "FILE0001"
            assert out["name"] == "截图 1.png"
            assert out["mime"] == "image/png"
            assert out["size"] == len(payload)
        finally:
            await proxy.close()
            await up.close()

    _run(_case())
    assert seen["body"] == body                                # 一个字节都没改
    assert seen["content_type"] == content_type                # 边界原样
    assert seen["auth"] == f"Bearer {bound}"                   # 用登录用户的 device_key
    assert int(seen["length"]) == len(body)


def test_post_file_maps_upstream_413_to_chinese(secrets, user, bound, monkeypatch):
    """上游 413 ⇒ 本地 413 + 中文文案（不把上游英文/内部细节甩给用户）。"""

    async def _case():
        async def upstream_upload(request):
            await request.read()
            return web.json_response(
                {"error": "payload too large", "code": "file_too_large"}, status=413
            )

        up_app, proxy_app = _proxy_apps(user, upload=upstream_upload)
        up = TestServer(up_app)
        proxy = TestClient(TestServer(proxy_app))
        await up.start_server()
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", str(up.make_url("")).rstrip("/"))
        await proxy.start_server()
        try:
            body, content_type = _multipart(data=b"too big")
            response = await proxy.post(
                "/api/im/files", data=body, headers={"Content-Type": content_type}
            )
            assert response.status == 413
            out = await response.json()
            assert out["ok"] is False
            assert "文件超过 25MB" in out["error"]
            assert "payload too large" not in out["error"]      # 上游原文不外泄
        finally:
            await proxy.close()
            await up.close()

    _run(_case())


def test_post_file_maps_upstream_401_to_login_required(secrets, user, bound, monkeypatch):
    """上游 401 ⇒ 本地 401 + ``login_required``（页面跳登录，而不是「未绑定」）。"""

    async def _case():
        async def upstream_upload(request):
            await request.read()
            return web.json_response({"error": "invalid credential"}, status=401)

        up_app, proxy_app = _proxy_apps(user, upload=upstream_upload)
        up = TestServer(up_app)
        proxy = TestClient(TestServer(proxy_app))
        await up.start_server()
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", str(up.make_url("")).rstrip("/"))
        await proxy.start_server()
        try:
            body, content_type = _multipart()
            response = await proxy.post(
                "/api/im/files", data=body, headers={"Content-Type": content_type}
            )
            assert response.status == 401
            out = await response.json()
            assert out["login_required"] is True
            assert out["error"] != UNBOUND_ERROR
        finally:
            await proxy.close()
            await up.close()

    _run(_case())


def test_post_file_rejects_oversized_declared_length_locally(secrets, user, bound, monkeypatch):
    """声明长度就超上限 ⇒ 本地直接 413（不把 27MB 往上游搬一遍）。"""
    calls: list = []

    async def _flute_upload(*args, **kwargs):        # 不该被调用
        calls.append(args)
        return 201, {"file_id": "X"}

    monkeypatch.setattr(im, "flute_upload", _flute_upload)
    request = _request(
        "POST", "/api/im/files", user=user,
        headers={
            "Content-Type": "multipart/form-data; boundary=x",
            "Content-Length": str(27 * MB),
        },
    )
    response = _run(post_file(request))
    assert response.status == 413
    assert "文件超过 25MB" in _body(response)["error"]
    assert calls == []


def test_post_file_rejects_non_multipart(secrets, user, bound):
    request = _request(
        "POST", "/api/im/files", user=user,
        headers={"Content-Type": "application/json", "Content-Length": "2"},
    )
    response = _run(post_file(request))
    assert response.status == 400
    assert "multipart/form-data" in _body(response)["error"]


def test_post_file_requires_login_then_credential(secrets, user):
    anonymous = _request(
        "POST", "/api/im/files",
        headers={"Content-Type": "multipart/form-data; boundary=x", "Content-Length": "10"},
    )
    assert _run(post_file(anonymous)).status == 401

    unbound = _request(
        "POST", "/api/im/files", user=user,
        headers={"Content-Type": "multipart/form-data; boundary=x", "Content-Length": "10"},
    )
    response = _run(post_file(unbound))
    assert response.status == 503
    assert _body(response)["error"] == UNBOUND_ERROR


# ══════════════════════════════════════════════════════════════════
#  B. 下载代理
# ══════════════════════════════════════════════════════════════════


def test_get_file_relays_bytes_and_headers(secrets, user, bound, monkeypatch):
    """200 ⇒ 字节逐位相同，三个头原样（谁 inline / 谁下载由上游按 mime 决定）。"""
    data = b"\x89PNG" + bytes(range(256)) * 8

    async def _case():
        async def upstream_download(request):
            assert request.match_info["file_id"] == "FILE0001"
            resp = web.StreamResponse(
                headers={
                    "Content-Type": "image/png",
                    "Content-Length": str(len(data)),
                    "Content-Disposition": "inline; filename=\"a.png\"",
                }
            )
            await resp.prepare(request)
            for start in range(0, len(data), 97):        # 故意切碎：证明是流式搬运
                await resp.write(data[start:start + 97])
            await resp.write_eof()
            return resp

        up_app, proxy_app = _proxy_apps(user, download=upstream_download)
        up = TestServer(up_app)
        proxy = TestClient(TestServer(proxy_app))
        await up.start_server()
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", str(up.make_url("")).rstrip("/"))
        await proxy.start_server()
        try:
            response = await proxy.get("/api/im/files/FILE0001")
            assert response.status == 200
            assert response.headers["Content-Type"] == "image/png"
            assert response.headers["Content-Disposition"].startswith("inline")
            assert response.headers["Content-Length"] == str(len(data))
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert await response.read() == data
        finally:
            await proxy.close()
            await up.close()

    _run(_case())


def test_get_file_maps_upstream_403_to_chinese(secrets, user, bound, monkeypatch):
    """上游 403 ⇒ 本地 403「你没有权限查看这个附件」（同码，不是 503 未绑定）。"""

    async def _case():
        async def upstream_download(request):
            return web.json_response(
                {"error": "无权下载该附件", "code": "file_forbidden"}, status=403
            )

        up_app, proxy_app = _proxy_apps(user, download=upstream_download)
        up = TestServer(up_app)
        proxy = TestClient(TestServer(proxy_app))
        await up.start_server()
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", str(up.make_url("")).rstrip("/"))
        await proxy.start_server()
        try:
            response = await proxy.get("/api/im/files/FILE0001")
            assert response.status == 403
            out = await response.json()
            assert out["error"] == "你没有权限查看这个附件"
        finally:
            await proxy.close()
            await up.close()

    _run(_case())


def test_get_file_maps_upstream_404(secrets, user, bound, monkeypatch):
    async def _case():
        async def upstream_download(request):
            return web.json_response({"error": "附件不存在"}, status=404)

        up_app, proxy_app = _proxy_apps(user, download=upstream_download)
        up = TestServer(up_app)
        proxy = TestClient(TestServer(proxy_app))
        await up.start_server()
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", str(up.make_url("")).rstrip("/"))
        await proxy.start_server()
        try:
            response = await proxy.get("/api/im/files/NOPE")
            assert response.status == 404
            assert "附件不存在" in (await response.json())["error"]
        finally:
            await proxy.close()
            await up.close()

    _run(_case())


def test_get_file_requires_credential(secrets, user):
    request = _request("GET", "/api/im/files/F1", user=user, file_id="F1")
    response = _run(get_file(request))
    assert response.status == 503
    assert _body(response)["error"] == UNBOUND_ERROR


# ══════════════════════════════════════════════════════════════════
#  C. `post_message` 透传 `meta.attachments`（白名单是安全项）
# ══════════════════════════════════════════════════════════════════


def _fake_flute(monkeypatch, *, reply):
    """把 ``im.flute_call`` 钉住，记录 ``(method, path, body, token)``。"""
    calls: list[tuple[str, str, dict | None, str]] = []

    async def _call(method, path, *, token, body=None, timeout=None):
        calls.append((method, path, body, token))
        return reply

    monkeypatch.setattr(im, "flute_call", _call)
    return calls


def _message_request(user, body):
    request = make_mocked_request("POST", "/api/im/messages")
    request["user"] = user

    async def _json():
        return body

    request.json = _json          # type: ignore[method-assign]
    return request


def test_post_message_passes_whitelisted_attachments(secrets, user, bound, monkeypatch):
    """附件出现在上游 payload 里，且**只有**白名单字段（``evil`` 必须被丢掉）。

    顺带钉住两件事：``meta`` 里别的键不转发（客户端不能替智能体塞 reply_to 之类），
    以及 ``size`` 是数字、``kind`` 是字符串。
    """
    calls = _fake_flute(
        monkeypatch,
        reply=(201, {"msg_id": "m1", "conversation_id": "c1", "seq": 3}),
    )
    request = _message_request(user, {
        "to": PEER,
        "content": "[图片] a.png",
        "client_msg_id": "m1",
        "meta": {
            "attachments": [
                {"file_id": "F1", "name": "a.png", "mime": "image/png",
                 "size": 12, "kind": "image", "evil": 1},
                {"file_id": "F2", "name": "b.pdf", "mime": "application/pdf",
                 "size": "not-a-number", "reactions": [{"emoji": "👍"}]},
            ],
            "reply_to": "should-not-be-forwarded",
        },
    })
    response = _run(post_message(request))
    assert response.status == 201

    _method, _path, payload, token = calls[0]
    assert token == bound
    assert payload["meta"] == {"attachments": [
        {"file_id": "F1", "name": "a.png", "mime": "image/png", "size": 12, "kind": "image"},
        {"file_id": "F2", "name": "b.pdf", "mime": "application/pdf"},   # 脏 size 被丢
    ]}
    assert "reply_to" not in payload["meta"]
    assert _body(response)["message"]["meta"]["attachments"][0]["file_id"] == "F1"


def test_post_message_rejects_non_list_attachments(secrets, user, bound, monkeypatch):
    """不是数组 ⇒ 400，且不拿脏请求去试探上游。"""
    calls = _fake_flute(monkeypatch, reply=(201, {"seq": 1, "conversation_id": "c1"}))
    for bad in ("a.png", {"file_id": "F1"}, 3):
        response = _run(post_message(_message_request(user, {
            "to": PEER, "content": "x", "meta": {"attachments": bad},
        })))
        assert response.status == 400, bad
        assert "meta.attachments 必须是数组" in _body(response)["error"]
    assert calls == []


def test_post_message_rejects_attachment_without_file_id(secrets, user, bound, monkeypatch):
    calls = _fake_flute(monkeypatch, reply=(201, {"seq": 1, "conversation_id": "c1"}))
    for bad in ({"name": "a.png"}, {"file_id": "  "}, "a.png", 7):
        response = _run(post_message(_message_request(user, {
            "to": PEER, "content": "x", "meta": {"attachments": [bad]},
        })))
        assert response.status == 400, bad
    assert calls == []


def test_post_message_without_meta_sends_no_meta_key(secrets, user, bound, monkeypatch):
    """纯文字消息 payload 一个字都不变（附件不能顺手改动既有形状）。"""
    calls = _fake_flute(
        monkeypatch, reply=(201, {"msg_id": "m2", "conversation_id": "c1", "seq": 4}),
    )
    response = _run(post_message(_message_request(user, {
        "to": PEER, "content": "纯文字", "client_msg_id": "m2",
    })))
    assert response.status == 201
    _method, _path, payload, _token = calls[0]
    assert payload == {"to": PEER, "msg_type": "chat", "content": "纯文字", "msg_id": "m2"}
    assert _body(response)["message"]["meta"] == {}


def test_post_message_still_rejects_empty_content_with_attachments(secrets, user, bound, monkeypatch):
    """附件**不**给空正文开口子：占位文案由前端填，服务端既有约束不动。"""
    calls = _fake_flute(monkeypatch, reply=(201, {"seq": 1}))
    response = _run(post_message(_message_request(user, {
        "to": PEER, "content": "   ",
        "meta": {"attachments": [{"file_id": "F1"}]},
    })))
    assert response.status == 400
    assert _body(response)["error"] == "content 不能为空"
    assert calls == []


# ══════════════════════════════════════════════════════════════════
#  形状：读路径的白名单与老数据兼容
# ══════════════════════════════════════════════════════════════════


def test_attachment_view_keeps_only_whitelisted_fields():
    view = attachment_view({"file_id": " F1 ", "name": "a.png", "mime": "image/png",
                            "size": 9, "kind": "image", "evil": 1, "extra": {"x": 1}})
    assert view == {"file_id": "F1", "name": "a.png", "mime": "image/png",
                    "size": 9, "kind": "image"}
    assert attachment_view({"name": "no-id"}) is None
    assert attachment_view("F1") is None


def test_attachments_of_is_lenient_for_history():
    """读路径宽容：字符串 meta / 坏项 / 非数组 ⇒ 能读的都读，绝不抛。"""
    assert attachments_of(None) == []
    assert attachments_of('{"attachments":[{"file_id":"F1"}]}') == [{"file_id": "F1"}]
    assert attachments_of("{not json") == []
    assert attachments_of({"attachments": "F1"}) == []
    assert attachments_of({"attachments": [{"file_id": "F1"}, {"name": "x"}, 3]}) == [
        {"file_id": "F1"}
    ]


def test_message_view_exposes_attachments_for_old_and_new_rows():
    new = message_view({"seq": 5, "content": "[图片] a.png", "meta": {
        "attachments": [{"file_id": "F1", "name": "a.png", "mime": "image/png",
                         "size": 9, "kind": "image", "evil": 1}],
    }})
    assert new["meta"]["attachments"] == [
        {"file_id": "F1", "name": "a.png", "mime": "image/png", "size": 9, "kind": "image"}
    ]
    old = message_view({"seq": 1, "content": "老消息"})     # 没有 meta
    assert old["meta"] == {}
    assert old["content"] == "老消息"


def test_parse_meta_attachments_requires_object_meta():
    with pytest.raises(ValueError):
        parse_meta_attachments("a.png")
    assert parse_meta_attachments(None) == []
    assert parse_meta_attachments({}) == []
    assert parse_meta_attachments({"attachments": []}) == []


# ══════════════════════════════════════════════════════════════════
#  路由登记（漏登记 = 页面 404，单测替他兜住）
# ══════════════════════════════════════════════════════════════════


def test_register_wires_file_routes():
    app = web.Application()
    im.register(app)
    routes = {(route.resource.canonical, route.method) for route in app.router.routes()}
    assert ("/api/im/files", "POST") in routes
    assert ("/api/im/files/{file_id}", "GET") in routes
