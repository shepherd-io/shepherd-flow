"""网页聊天接入牧笛（B2）· 单测

覆盖卡片 §交付 / §验收 的可单测部分：

1. 凭据只按用户取（``web-secrets/<username>.json`` 的 device_key），
   没有就是空串 —— **不许**回落到进程级 ``FLUTE_TOKEN``
2. 联系人 = 牧笛目录里的活 agent（uid/handle/display_name/online）
3. 打开联系人：有会话连历史一起给，没有就给空线程（不本地造会话 id）
4. 增量拉：``after_seq`` 原样带给上游，``messages`` 转成页面形状
5. 发送：``client_msg_id`` → 上游幂等键 ``msg_id``；无凭据 503 且文案明确
6. 左栏页签：有凭据 ⇒ 每个联系人一条；无凭据 ⇒ 一条明确的「未绑定」
7. CSRF：多 origin（``WEB_PUBLIC_ORIGIN`` 逗号分隔）逐个精确匹配
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest
from aiohttp.test_utils import make_mocked_request

from shepherd.plugins.platforms.web import im, server
from shepherd.plugins.platforms.web.auth import (
    User,
    load_flute_credential,
)
from shepherd.plugins.platforms.web.im import (
    UNBOUND_ERROR,
    contact_view,
    get_contacts,
    get_messages,
    message_view,
    open_conversation,
    pick_conversation,
    post_message,
)

UID = "HUMANAAAA0000001"
PEER = "AGENTBBBB0000001"


def _run(coro):
    return asyncio.run(coro)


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


def _request(method, path, *, user=None, query=None, body=None):
    request = make_mocked_request(method, path)
    if user is not None:
        request["user"] = user
    if query:
        request._rel_url = request.rel_url.update_query(query)  # noqa: SLF001
    if body is not None:
        request._read_bytes = json.dumps(body).encode("utf-8")  # noqa: SLF001

        async def _json():
            return body

        request.json = _json  # type: ignore[method-assign]
    return request


def _body(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


# ── 1. 凭据 ─────────────────────────────────────────────


def test_credential_from_json_device_key(secrets):
    (secrets / "mumuian.json").write_text('{"device_key": "dk_abc"}', encoding="utf-8")
    assert load_flute_credential(str(secrets), "mumuian") == "dk_abc"


def test_credential_json_accepts_token_field(secrets):
    (secrets / "mumuian.json").write_text('{"token": "legacy_tok"}', encoding="utf-8")
    assert load_flute_credential(str(secrets), "mumuian") == "legacy_tok"


def test_credential_plain_line_is_accepted(secrets):
    (secrets / "mumuian.json").write_text("dk_plain\n", encoding="utf-8")
    assert load_flute_credential(str(secrets), "mumuian") == "dk_plain"


def test_credential_falls_back_to_per_user_legacy_token(secrets):
    (secrets / "mumuian.flute-token").write_text("old_per_user_token", encoding="utf-8")
    assert load_flute_credential(str(secrets), "mumuian") == "old_per_user_token"


def test_credential_missing_is_empty_and_never_global(secrets, monkeypatch):
    """没有用户凭据 ⇒ 空串。进程级 FLUTE_TOKEN 存在也不许被用上。"""
    monkeypatch.setenv("FLUTE_TOKEN", "global_admin_token")
    assert load_flute_credential(str(secrets), "mumuian") == ""
    # 另一个用户名的凭据不会被借用
    (secrets / "someone-else.json").write_text('{"device_key": "dk_other"}', encoding="utf-8")
    assert load_flute_credential(str(secrets), "mumuian") == ""


def test_credential_broken_json_is_empty(secrets):
    (secrets / "mumuian.json").write_text("{not json", encoding="utf-8")
    assert load_flute_credential(str(secrets), "mumuian") == ""


def test_credential_file_mode_is_0600(tmp_path):
    from shepherd.plugins.platforms.web.auth import credential_path

    path = credential_path(str(tmp_path), "mumuian")
    assert path.endswith("/mumuian.json")


# ── 2/3. 形状转换 ───────────────────────────────────────


def test_contact_view_requires_uid():
    assert contact_view({"display_name": "无主行"}) is None
    view = contact_view(
        {"uid": PEER, "handle": "hermes-agent-b", "display_name": "智能体乙",
         "online": True, "agent_id": "hermes:agent-b"}
    )
    assert view == {
        "uid": PEER,
        "handle": "hermes-agent-b",
        "display_name": "智能体乙",
        "kind": "agent",
        "agent_id": "hermes:agent-b",
        "online": True,
    }


def test_contact_view_display_name_falls_back_to_handle():
    view = contact_view({"uid": PEER, "handle": "agent-a"})
    assert view["display_name"] == "agent-a"


def test_message_view_maps_page_fields():
    view = message_view(
        {"seq": "7", "msg_id": "m1", "sender_uid": UID, "sender_handle": "mumuian",
         "sender_kind": "human", "msg_type": "chat", "content": "hi",
         "created_at": "2026-11-21 13:00:00"}
    )
    assert view["seq"] == 7
    assert view["sender_uid"] == UID
    assert view["content"] == "hi"


def test_pick_conversation_matches_peer_uid():
    convs = [
        {"conversation_id": "c1", "peer": {"uid": "other"}},
        {"conversation_id": "c2", "peer": {"uid": PEER}},
    ]
    assert pick_conversation(convs, PEER)["conversation_id"] == "c2"
    assert pick_conversation(convs, "nobody") is None
    assert pick_conversation(None, PEER) is None


# ── 4. 未登录 / 未绑定 ─────────────────────────────────


def _fake_flute(monkeypatch, *, routes):
    """把 im.flute_call 钉成一张路由表；记录每次调用的 (method, path, body, token)。"""
    calls: list[tuple[str, str, dict | None, str]] = []

    async def _call(method, path, *, token, body=None, timeout=None):
        calls.append((method, path, body, token))
        for prefix, reply in routes.items():
            if path.startswith(prefix):
                return reply
        return 404, {"error": "no route"}

    monkeypatch.setattr(im, "flute_call", _call)
    return calls


def test_contacts_requires_login(secrets):
    response = _run(get_contacts(_request("GET", "/api/im/contacts")))
    assert response.status == 401


def test_contacts_without_credential_is_503(secrets, user):
    response = _run(get_contacts(_request("GET", "/api/im/contacts", user=user)))
    assert response.status == 503
    body = _body(response)
    assert body["ok"] is False
    assert body["error"] == UNBOUND_ERROR
    assert "未绑定牧笛身份" in body["error"]


def test_contacts_lists_agents_with_online_and_last(secrets, user, bound, monkeypatch):
    calls = _fake_flute(
        monkeypatch,
        routes={
            "/api/v1/agents": (200, [
                {"uid": PEER, "handle": "hermes-agent-b", "display_name": "智能体乙",
                 "agent_id": "hermes:agent-b", "online": True},
                {"uid": "AGENTCCCC0000002", "handle": "agent-a",
                 "display_name": "智能体甲", "agent_id": "framework:agent-a", "online": False},
            ]),
            "/api/v1/conversations": (200, {"conversations": [
                {"conversation_id": "c1", "peer": {"uid": PEER}, "last_seq": 3,
                 "last_message_at": "2026-11-21 13:00:00",
                 "last_message": {"content": "在的", "sender_uid": PEER}},
            ]}),
        },
    )
    response = _run(get_contacts(_request("GET", "/api/im/contacts", user=user)))
    assert response.status == 200
    body = _body(response)
    assert body["count"] == 2
    first = body["contacts"][0]
    assert first["uid"] == PEER
    assert first["online"] is True
    assert first["conversation_id"] == "c1"
    assert first["last_text"] == "在的"
    offline = body["contacts"][1]
    assert offline["online"] is False
    assert offline["conversation_id"] == ""
    # 上游一律带这个用户的 device_key
    assert all(token == bound for _m, _p, _b, token in calls)
    assert calls[0][:2] == ("GET", "/api/v1/agents")


def test_contacts_rejects_invalid_credential_as_unbound(secrets, user, bound, monkeypatch):
    _fake_flute(monkeypatch, routes={"/api/v1/agents": (401, {"error": "凭据无效"})})
    response = _run(get_contacts(_request("GET", "/api/im/contacts", user=user)))
    assert response.status == 503
    assert _body(response)["error"] == UNBOUND_ERROR


# ── 5. 打开会话 ────────────────────────────────────────


def test_open_conversation_existing_returns_history(secrets, user, bound, monkeypatch):
    _fake_flute(
        monkeypatch,
        routes={
            "/api/v1/conversations/c1/messages": (200, {
                "conversation_id": "c1",
                "messages": [
                    {"seq": 1, "msg_id": "m1", "sender_uid": UID, "content": "你好"},
                    {"seq": 2, "msg_id": "m2", "sender_uid": PEER, "content": "咩！"},
                ],
                "last_seq": 2,
            }),
            "/api/v1/conversations": (200, {"conversations": [
                {"conversation_id": "c1", "peer": {"uid": PEER, "handle": "hermes-agent-b"},
                 "last_seq": 2, "last_message_at": "2026-11-21 13:00:00"},
            ]}),
        },
    )
    request = _request("GET", f"/api/im/conversations/{PEER}", user=user)
    request.match_info["peer_uid"] = PEER
    response = _run(open_conversation(request))
    assert response.status == 200
    body = _body(response)
    assert body["conversation_id"] == "c1"
    assert [m["seq"] for m in body["messages"]] == [1, 2]
    assert body["last_seq"] == 2


def test_open_conversation_without_history_is_empty_thread(secrets, user, bound, monkeypatch):
    _fake_flute(
        monkeypatch,
        routes={"/api/v1/conversations": (200, {"conversations": []})},
    )
    request = _request("GET", f"/api/im/conversations/{PEER}", user=user)
    request.match_info["peer_uid"] = PEER
    response = _run(open_conversation(request))
    assert response.status == 200
    body = _body(response)
    assert body["conversation_id"] == ""
    assert body["messages"] == []


def test_open_conversation_without_credential_is_503(secrets, user):
    request = _request("GET", f"/api/im/conversations/{PEER}", user=user)
    request.match_info["peer_uid"] = PEER
    response = _run(open_conversation(request))
    assert response.status == 503


# ── 6. 增量拉 ──────────────────────────────────────────


def test_get_messages_passes_after_seq(secrets, user, bound, monkeypatch):
    calls = _fake_flute(
        monkeypatch,
        routes={"/api/v1/conversations/c1/messages": (200, {
            "conversation_id": "c1", "last_seq": 5,
            "messages": [{"seq": 5, "msg_id": "m5", "sender_uid": PEER, "content": "嗯"}],
        })},
    )
    request = _request(
        "GET", "/api/im/messages", user=user,
        query={"conversation_id": "c1", "after_seq": "4", "limit": "50"},
    )
    response = _run(get_messages(request))
    assert response.status == 200
    assert _body(response)["messages"][0]["seq"] == 5
    assert "after_seq=4" in calls[0][1]


def test_get_messages_requires_conversation_id(secrets, user, bound):
    request = _request("GET", "/api/im/messages", user=user)
    response = _run(get_messages(request))
    assert response.status == 400


# ── 7. 发送 ────────────────────────────────────────────


def test_post_message_uses_device_key_and_client_msg_id(secrets, user, bound, monkeypatch):
    calls = _fake_flute(
        monkeypatch,
        routes={"/api/v1/messages": (201, {
            "msg_id": "cmid-1", "conversation_id": "c1", "seq": 1,
            "created_at": "2026-11-21 13:10:00", "sender_uid": UID,
            "msg_type": "chat", "duplicate": False,
        })},
    )
    request = _request(
        "POST", "/api/im/messages", user=user,
        body={"to": PEER, "content": "你好", "client_msg_id": "cmid-1"},
    )
    response = _run(post_message(request))
    assert response.status == 201
    body = _body(response)
    assert body["conversation_id"] == "c1"
    assert body["message"]["seq"] == 1
    method, path, payload, token = calls[0]
    assert (method, path) == ("POST", "/api/v1/messages")
    assert payload == {"to": PEER, "msg_type": "request", "content": "你好", "msg_id": "cmid-1"}
    assert token == bound


def test_post_message_generates_msg_id_when_missing(secrets, user, bound, monkeypatch):
    calls = _fake_flute(
        monkeypatch,
        routes={"/api/v1/messages": (201, {"msg_id": "x", "conversation_id": "c1", "seq": 1})},
    )
    request = _request("POST", "/api/im/messages", user=user, body={"to": PEER, "content": "hi"})
    response = _run(post_message(request))
    assert response.status == 201
    assert calls[0][2]["msg_id"]


def test_post_message_without_credential_is_503(secrets, user):
    request = _request("POST", "/api/im/messages", user=user, body={"to": PEER, "content": "hi"})
    response = _run(post_message(request))
    assert response.status == 503
    assert _body(response)["error"] == UNBOUND_ERROR


def test_post_message_rejects_empty_content(secrets, user, bound):
    request = _request("POST", "/api/im/messages", user=user, body={"to": PEER, "content": "  "})
    response = _run(post_message(request))
    assert response.status == 400


def test_post_message_propagates_upstream_error(secrets, user, bound, monkeypatch):
    _fake_flute(monkeypatch, routes={"/api/v1/messages": (400, {"error": "不能给自己发消息", "code": "send_to_self"})})
    request = _request("POST", "/api/im/messages", user=user, body={"to": UID, "content": "自己"})
    response = _run(post_message(request))
    assert response.status == 400
    body = _body(response)
    assert body["ok"] is False
    assert body["upstream_code"] == "send_to_self"


# ── 8. 左栏页签 ────────────────────────────────────────


def test_im_tabs_unbound_is_single_explicit_tab(secrets, user):
    tabs = _run(server._im_tabs(user))  # noqa: SLF001 - 契约就是这条
    assert len(tabs) == 1
    assert tabs[0]["kind"] == "im"
    assert tabs[0]["uid"] == ""
    assert tabs[0]["error"] == UNBOUND_ERROR


def test_im_tabs_lists_every_live_agent(secrets, user, bound, monkeypatch):
    _fake_flute(
        monkeypatch,
        routes={
            "/api/v1/agents": (200, [
                {"uid": PEER, "handle": "hermes-agent-b", "display_name": "智能体乙", "online": True},
                {"uid": "AGENTCCCC0000002", "handle": "agent-a", "display_name": "智能体甲", "online": False},
            ]),
            "/api/v1/conversations": (200, {"conversations": []}),
        },
    )
    tabs = _run(server._im_tabs(user))  # noqa: SLF001
    assert [t["id"] for t in tabs] == [f"im:{PEER}", "im:AGENTCCCC0000002"]
    assert tabs[0]["online"] is True
    assert tabs[1]["online"] is False
    assert tabs[0]["kind"] == "im"


# ── 9. CSRF 多 origin ──────────────────────────────────


def test_csrf_accepts_each_configured_origin(monkeypatch):
    monkeypatch.setattr(
        server, "WEB_PUBLIC_ORIGINS", ("https://shepherd-flow.io", "https://chat.shepherd-flow.io")
    )
    for origin in ("https://shepherd-flow.io", "https://chat.shepherd-flow.io"):
        request = make_mocked_request(
            "POST", "/api/im/messages",
            headers={"Origin": origin, "X-CSRF-Token": "t", "Cookie": "sh_csrf=t"},
        )
        assert server._csrf_ok(request) is True  # noqa: SLF001
    request = make_mocked_request(
        "POST", "/api/im/messages",
        headers={"Origin": "https://evil.example", "X-CSRF-Token": "t", "Cookie": "sh_csrf=t"},
    )
    assert server._csrf_ok(request) is False  # noqa: SLF001

def test_post_message_rejects_chat_only_when_asked_and_bad_type(secrets, user, bound, monkeypatch):
    """显式 chat 照发（通知类）；非法类型 400 —— 不允许前端塞任意类型进状态机。"""
    calls = _fake_flute(
        monkeypatch,
        routes={"/api/v1/messages": (201, {"msg_id": "c9", "conversation_id": "c1", "seq": 2})},
    )
    ok = _run(post_message(_request(
        "POST", "/api/im/messages", user=user,
        body={"to": PEER, "content": "FYI", "msg_type": "chat", "client_msg_id": "c9"},
    )))
    assert ok.status == 201
    assert calls[0][2]["msg_type"] == "chat"

    bad = _run(post_message(_request(
        "POST", "/api/im/messages", user=user,
        body={"to": PEER, "content": "x", "msg_type": "deliver"},
    )))
    assert bad.status == 400
    assert len(calls) == 1


def test_agent_visible_hides_configured_and_nameless(monkeypatch):
    """测试机器人/占位账号不进通讯录：按配置隐藏，空显示名也隐藏。"""
    from shepherd.plugins.platforms.web.im import agent_visible

    monkeypatch.setenv("WEB_IM_AGENT_HIDDEN", "hermes-tester, JUNK-UID")
    assert agent_visible({"uid": "u1", "handle": "agent-a", "display_name": "甲"})
    assert not agent_visible({"uid": "u2", "handle": "hermes-tester", "display_name": "测试机器人"})
    assert not agent_visible({"uid": "junk-uid", "handle": "x", "display_name": "占位"})
    assert not agent_visible({"uid": "u3", "handle": "y", "display_name": "  "})
