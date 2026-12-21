"""web 只读 Flute 调用携带登录用户凭据（#86）。

覆盖：

  ① ``_flute_json`` 走 ``im.flute_call`` 并带 ``Authorization``（登录用户的 device_key），
     任何情况下都不回落进程级 ``FLUTE_TOKEN``
  ② 全部读路径传 token：``_display_map`` / ``_flute_tabs`` / ``_last_flute_message``
  ③ ``/api/flute/channels`` 与 ``/api/flute/messages``：未登录 401、未绑定 503、绑定 200
  ④ 免登录（``WEB_AUTH=none``）只带空凭据：上游 401 ⇒ 明确「无登录凭据，仅回环可用」，
     不再伪装成 502
  ⑤ 上游 502 / error 文本原样映射；凭据不出现在错误文本里
  ⑥ ``_api_tabs`` 登录态走 ``_im_tabs(user)``；免登录离线页签带明确说明

⚠️ 本文件只用本地替身，不联网。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from shepherd.plugins.platforms.web import im, server
from shepherd.plugins.platforms.web.auth import User

UID = "HUMANAAAA0000001"
PEER = "AGENTBBBB0000001"
VALID_TOKEN = "dk_user"
GLOBAL_TOKEN = "global_admin_token"


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_display_cache():
    server._NAMES.clear()  # 模块级 5 分钟缓存，逐用例复位
    server._NAMES_AT = 0.0
    yield
    server._NAMES.clear()
    server._NAMES_AT = 0.0


@pytest.fixture()
def secrets(tmp_path, monkeypatch):
    path = tmp_path / "web-secrets"
    path.mkdir()
    monkeypatch.setenv("WEB_SECRETS_DIR", str(path))
    # 进程级兜底令牌存在也不许被只读路径用上（否则读操作会被署成管理员）
    monkeypatch.setenv("FLUTE_TOKEN", GLOBAL_TOKEN)
    return path


@pytest.fixture()
def user():
    return User(id=1, username="mumuian", flute_agent=UID, uid=UID)


@pytest.fixture()
def bound(secrets):
    (secrets / "mumuian.json").write_text(
        json.dumps({"device_key": VALID_TOKEN, "uid": UID}), encoding="utf-8"
    )
    return VALID_TOKEN


def _fake_flute(monkeypatch, *, require_token=True, overrides=None):
    """假牧笛：记录 ``(method, path, token)``，默认要求 ``Bearer dk_user``。"""
    calls: list[tuple[str, str, str]] = []

    async def _call(method, path, *, token, body=None, timeout=None):
        calls.append((method, path, token))
        if require_token and token != VALID_TOKEN:
            return 401, {"error": "需要凭据（智能体目录不对外公开）"}
        for prefix, reply in (overrides or {}).items():
            if path.startswith(prefix):
                return reply
        if path == "/api/v1/agents":
            return 200, [
                {
                    "uid": PEER,
                    "handle": "agent-b",
                    "display_name": "智能体乙",
                    "agent_id": "a1",
                    "online": True,
                }
            ]
        if path == "/api/v1/channels":
            return 200, [{"id": "c1", "name": "公共频道"}]
        if path.startswith("/api/v1/channels/") and "/messages" in path:
            return 200, [
                {
                    "id": "m1",
                    "sender": "a1",
                    "content": "在的",
                    "created_at": "2026-12-21 10:00:00",
                }
            ]
        if path == "/api/v1/conversations":
            return 200, {"conversations": []}
        return 404, {"error": "no route"}

    monkeypatch.setattr(im, "flute_call", _call)
    return calls


def _request(method, path, *, user=None, query=None, auth_enabled=True):
    app = web.Application()
    app["auth_enabled"] = auth_enabled
    app["tabs_override"] = None
    app["gateway"] = None
    app["store"] = None
    app["vertical"] = None
    request = make_mocked_request(method, path, app=app)
    if user is not None:
        request["user"] = user
    if query:
        request._rel_url = request.rel_url.update_query(query)
    return request


def _body(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


def _raw(response) -> str:
    return (response.body or b"").decode("utf-8")


# ── ① _flute_json 走 im.flute_call ────────────────────


def test_flute_json_goes_through_flute_call_with_token(monkeypatch):
    calls = _fake_flute(monkeypatch)

    status, agents = _run(server._flute_json("/api/v1/agents", VALID_TOKEN))

    assert status == 200
    assert agents[0]["display_name"] == "智能体乙"
    assert calls == [("GET", "/api/v1/agents", VALID_TOKEN)]


def test_flute_json_empty_token_never_falls_back_to_global_token(monkeypatch):
    calls = _fake_flute(monkeypatch, require_token=False)

    status, _payload = _run(server._flute_json("/api/v1/agents", ""))

    assert status == 200
    # 免登录形态只带空凭据：env 里的 FLUTE_TOKEN 一个字符都不许出现
    assert calls == [("GET", "/api/v1/agents", "")]
    assert GLOBAL_TOKEN not in json.dumps(calls)


# ── ② 全部读路径传 token ───────────────────────────────


def test_display_map_uses_logged_in_token(monkeypatch):
    calls = _fake_flute(monkeypatch)

    names = _run(server._display_map(VALID_TOKEN))

    assert names == {"a1": "智能体乙"}
    assert calls == [("GET", "/api/v1/agents", VALID_TOKEN)]


def test_flute_tabs_uses_token_for_channels_and_agents(monkeypatch):
    calls = _fake_flute(monkeypatch)

    tabs = _run(server._flute_tabs(VALID_TOKEN))

    assert [t["id"] for t in tabs] == ["flute:c1"]
    assert tabs[0]["title"] == "公共频道"
    assert [c[1] for c in calls] == ["/api/v1/channels", "/api/v1/agents"]
    assert all(token == VALID_TOKEN for _m, _p, token in calls)


def test_last_flute_message_uses_token(monkeypatch):
    calls = _fake_flute(monkeypatch)

    last = _run(server._last_flute_message("c1", VALID_TOKEN))

    assert last == {"text": "在的", "at": "2026-12-21 10:00:00"}
    assert calls == [("GET", "/api/v1/channels/c1/messages?limit=1", VALID_TOKEN)]


def test_flute_tabs_without_token_marks_loopback_only(monkeypatch):
    calls = _fake_flute(monkeypatch)

    tabs = _run(server._flute_tabs(""))

    assert tabs[0]["id"] == "flute:offline"
    assert tabs[0]["error"] == server.FLUTE_NO_CREDENTIAL_ERROR
    assert "仅回环可用" in tabs[0]["error"]
    assert calls == [("GET", "/api/v1/channels", "")]


def test_flute_tabs_rejected_token_says_unbound_not_raw_exception(monkeypatch):
    _fake_flute(monkeypatch)

    tabs = _run(server._flute_tabs("wrong-token"))

    assert tabs[0]["error"] == im.UNBOUND_ERROR
    assert "wrong-token" not in tabs[0]["error"]


# ── ③ /api/flute/channels ──────────────────────────────


def test_flute_channels_requires_login_when_auth_enabled(monkeypatch):
    calls = _fake_flute(monkeypatch)

    response = _run(server._flute_channels(_request("GET", "/api/flute/channels")))

    assert response.status == 401
    assert _body(response)["error"] == "未登录"
    assert calls == []


def test_flute_channels_unbound_is_503_and_never_uses_global_token(monkeypatch, user):
    calls = _fake_flute(monkeypatch)

    response = _run(
        server._flute_channels(_request("GET", "/api/flute/channels", user=user))
    )

    assert response.status == 503
    assert _body(response)["error"] == im.UNBOUND_ERROR
    assert calls == []
    assert GLOBAL_TOKEN not in _raw(response)


def test_flute_channels_bound_user_returns_channels(monkeypatch, user, bound):
    calls = _fake_flute(monkeypatch)

    response = _run(
        server._flute_channels(_request("GET", "/api/flute/channels", user=user))
    )

    assert response.status == 200
    assert _body(response)["channels"] == [{"id": "c1", "name": "公共频道"}]
    assert calls == [("GET", "/api/v1/channels", bound)]
    assert GLOBAL_TOKEN not in json.dumps(calls)


def test_flute_channels_login_disabled_loopback_success(monkeypatch):
    calls = _fake_flute(monkeypatch, require_token=False)

    request = _request("GET", "/api/flute/channels", auth_enabled=False)
    response = _run(server._flute_channels(request))

    assert response.status == 200
    assert calls == [("GET", "/api/v1/channels", "")]
    assert GLOBAL_TOKEN not in json.dumps(calls)


def test_flute_channels_login_disabled_non_loopback_401_is_explicit(monkeypatch):
    calls = _fake_flute(monkeypatch)

    request = _request("GET", "/api/flute/channels", auth_enabled=False)
    response = _run(server._flute_channels(request))

    assert response.status == 401
    body = _body(response)
    assert body["ok"] is False
    assert body["error"] == server.FLUTE_NO_CREDENTIAL_ERROR
    assert "仅回环可用" in body["error"]
    assert body["upstream_status"] == 401
    assert body["loopback_only"] is True
    assert calls == [("GET", "/api/v1/channels", "")]
    assert GLOBAL_TOKEN not in _raw(response)


# ── ③ /api/flute/messages ──────────────────────────────


def test_flute_messages_bound_user_sends_token_to_upstream_and_map(
    monkeypatch, user, bound
):
    calls = _fake_flute(monkeypatch)
    request = _request(
        "GET", "/api/flute/messages", user=user, query={"channel": "c1", "limit": "10"}
    )

    response = _run(server._flute_messages(request))

    assert response.status == 200
    body = _body(response)
    assert body["ok"] is True
    assert body["messages"][0]["sender_name"] == "智能体乙"
    assert [c[1] for c in calls] == [
        "/api/v1/channels/c1/messages?limit=10",
        "/api/v1/agents",
    ]
    assert all(token == bound for _m, _p, token in calls)


def test_flute_messages_unbound_is_503(monkeypatch, user):
    calls = _fake_flute(monkeypatch)
    request = _request(
        "GET", "/api/flute/messages", user=user, query={"channel": "c1"}
    )

    response = _run(server._flute_messages(request))

    assert response.status == 503
    assert _body(response)["error"] == im.UNBOUND_ERROR
    assert calls == []


def test_flute_messages_login_disabled_non_loopback_401_is_explicit(monkeypatch):
    calls = _fake_flute(monkeypatch)
    request = _request(
        "GET",
        "/api/flute/messages",
        auth_enabled=False,
        query={"channel": "c1"},
    )

    response = _run(server._flute_messages(request))

    assert response.status == 401
    body = _body(response)
    assert body["error"] == server.FLUTE_NO_CREDENTIAL_ERROR
    assert body["upstream_status"] == 401
    assert calls == [("GET", "/api/v1/channels/c1/messages?limit=50", "")]


# ── ⑤ 502 / error 文本 ─────────────────────────────────


def test_flute_channels_502_keeps_flute_call_error_text(monkeypatch, user, bound):
    text = "牧笛不可达：OSError: boom"
    _fake_flute(monkeypatch, overrides={"/api/v1/channels": (502, {"error": text})})

    response = _run(
        server._flute_channels(_request("GET", "/api/flute/channels", user=user))
    )

    assert response.status == 502
    body = _body(response)
    assert body["ok"] is False
    assert body["error"] == text
    assert body["upstream_status"] == 502


def test_flute_tabs_502_keeps_flute_call_error_text(monkeypatch):
    text = "牧笛不可达：OSError: boom"
    _fake_flute(monkeypatch, overrides={"/api/v1/channels": (502, {"error": text})})

    tabs = _run(server._flute_tabs(VALID_TOKEN))

    assert tabs[0]["id"] == "flute:offline"
    assert tabs[0]["error"] == text


# ── ⑥ _api_tabs ────────────────────────────────────────


def test_api_tabs_logged_in_uses_im_tabs_with_user_credential(
    monkeypatch, user, bound
):
    calls = _fake_flute(monkeypatch)
    request = _request("GET", "/api/tabs", user=user)

    response = _run(server._api_tabs(request))

    assert response.status == 200
    tabs = _body(response)
    assert tabs[0]["kind"] == "im"
    assert tabs[0]["id"] == f"im:{PEER}"
    assert all(token == bound for _m, _p, token in calls)
    assert {c[1] for c in calls} == {"/api/v1/agents", "/api/v1/conversations"}


def test_api_tabs_login_disabled_offline_tab_explains_loopback_only(monkeypatch):
    calls = _fake_flute(monkeypatch)
    request = _request("GET", "/api/tabs", auth_enabled=False)

    response = _run(server._api_tabs(request))

    assert response.status == 200
    tabs = _body(response)
    flute = [t for t in tabs if t.get("kind") == "flute"]
    assert flute and flute[0]["id"] == "flute:offline"
    assert flute[0]["error"] == server.FLUTE_NO_CREDENTIAL_ERROR
    assert calls == [("GET", "/api/v1/channels", "")]
    assert GLOBAL_TOKEN not in json.dumps(calls)
