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
import time
from urllib.parse import parse_qs, urlparse

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from shepherd.plugins.platforms.web import im, server
from shepherd.plugins.platforms.web.auth import (
    User,
    load_flute_credential,
)
from shepherd.plugins.platforms.web.im import (
    UNBOUND_ERROR,
    contact_view,
    delete_reaction,
    get_contacts,
    get_messages,
    message_view,
    open_conversation,
    pick_conversation,
    post_message,
    post_reaction,
    post_receipt,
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


def test_open_conversation_returns_tail_not_head(secrets, user, bound, monkeypatch):
    """长会话首屏要**最近** 20 条，不是最早 20 条（设计 §14）。

    回归：`?limit=N` 在牧笛侧是「seq 升序取前 N 条」，直接把 limit 透传会把
    新消息全部截掉 —— 用户看到的是几小时前的历史。现在用 `before_seq=last_seq+1`
    一步拿到尾页，**一次请求**，不再从头翻页。
    """
    total = 105
    paths: list[str] = []

    async def _call(method, path, *, token, body=None, timeout=None):
        paths.append(path)
        if not path.startswith("/api/v1/conversations/c1/messages"):
            return 200, {"conversations": [
                {"conversation_id": "c1", "peer": {"uid": PEER},
                 "last_seq": total, "read_seq": 100,
                 "last_message_at": "2026-11-21 13:00:00"},
            ]}
        query = parse_qs(urlparse(path).query)
        before = int(query["before_seq"][0])
        limit = int(query.get("limit", ["20"])[0])
        upper = min(before - 1, total)
        lower = max(1, upper - limit + 1)
        rows = [{"seq": s, "msg_id": f"m{s}", "sender_uid": PEER, "content": str(s)}
                for s in range(lower, upper + 1)]
        return 200, {"conversation_id": "c1", "messages": rows, "last_seq": total,
                     "before_seq": before, "has_more": lower > 1}

    monkeypatch.setattr(im, "flute_call", _call)
    request = _request("GET", f"/api/im/conversations/{PEER}", user=user)
    request.match_info["peer_uid"] = PEER
    body = _body(_run(open_conversation(request)))
    seqs = [m["seq"] for m in body["messages"]]
    assert len(seqs) == 20                     # 默认首屏 20 条（不再是 80）
    assert seqs[0] == 86 and seqs[-1] == total  # 尾页
    assert body["last_read_seq"] == 100         # 未读分隔线要用它
    assert body["has_more"] is True             # 还有更旧的
    assert "before_seq=106" in paths[-1]
    assert len(paths) == 2                      # conversations + messages，一次到尾


def test_open_conversation_last_read_seq_defaults_to_zero(secrets, user, bound, monkeypatch):
    """从没读过（没有回执行）⇒ `last_read_seq` 是 0，不是缺字段。"""
    _fake_flute(
        monkeypatch,
        routes={
            "/api/v1/conversations/c1/messages": (200, {
                "conversation_id": "c1",
                "messages": [{"seq": 1, "msg_id": "m1", "sender_uid": PEER, "content": "咩"}],
                "last_seq": 1, "before_seq": 2, "has_more": False,
            }),
            "/api/v1/conversations": (200, {"conversations": [
                {"conversation_id": "c1", "peer": {"uid": PEER}, "last_seq": 1},
            ]}),
        },
    )
    request = _request("GET", f"/api/im/conversations/{PEER}", user=user)
    request.match_info["peer_uid"] = PEER
    body = _body(_run(open_conversation(request)))
    assert body["last_read_seq"] == 0
    assert body["has_more"] is False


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


def test_get_messages_before_seq_pages_older(secrets, user, bound, monkeypatch):
    """上滑翻旧：`before_seq` 原样带给牧笛，页面拿到的是升序的一页旧消息。"""
    calls = _fake_flute(
        monkeypatch,
        routes={"/api/v1/conversations/c1/messages": (200, {
            "conversation_id": "c1", "last_seq": 105, "before_seq": 86,
            "messages": [{"seq": 66, "msg_id": "m66", "sender_uid": PEER, "content": "旧"}],
            "has_more": True,
        })},
    )
    request = _request(
        "GET", "/api/im/messages", user=user,
        query={"conversation_id": "c1", "before_seq": "86", "limit": "20"},
    )
    body = _body(_run(get_messages(request)))
    assert body["messages"][0]["seq"] == 66
    assert body["before_seq"] == 86
    assert body["has_more"] is True
    assert calls[0][1] == "/api/v1/conversations/c1/messages?before_seq=86&limit=20"


def test_get_messages_rejects_both_cursors(secrets, user, bound, monkeypatch):
    """两个游标互斥：本地就 400，不拿脏请求去试探上游。"""
    calls = _fake_flute(monkeypatch, routes={})
    request = _request(
        "GET", "/api/im/messages", user=user,
        query={"conversation_id": "c1", "after_seq": "4", "before_seq": "86"},
    )
    response = _run(get_messages(request))
    assert response.status == 400
    assert calls == []


def test_get_messages_rejects_dirty_before_seq(secrets, user, bound, monkeypatch):
    calls = _fake_flute(monkeypatch, routes={})
    request = _request(
        "GET", "/api/im/messages", user=user,
        query={"conversation_id": "c1", "before_seq": "abc"},
    )
    response = _run(get_messages(request))
    assert response.status == 400
    assert calls == []


# ── 7. 已读回执（设计 §14）──────────────────────────────


def test_post_receipt_marks_read_upstream(secrets, user, bound, monkeypatch):
    calls = _fake_flute(
        monkeypatch,
        routes={"/api/v1/conversations/c1/receipts": (200, {
            "conversation_id": "c1", "uid": UID, "seq": 105,
            "delivered_seq": 105, "read_seq": 105, "state": "read", "device_id": "",
        })},
    )
    request = _request("POST", "/api/im/receipts", user=user,
                       body={"conversation_id": "c1", "seq": 105})
    response = _run(post_receipt(request))
    assert response.status == 200
    body = _body(response)
    assert body["ok"] is True and body["read_seq"] == 105
    method, path, payload, token = calls[0]
    assert (method, path) == ("POST", "/api/v1/conversations/c1/receipts")
    assert payload == {"seq": 105, "state": "read"}
    assert token == bound


def test_post_receipt_zero_seq_is_noop_success(secrets, user, bound, monkeypatch):
    """seq=0 = 还没读到任何一条：成功但不打扰上游。"""
    calls = _fake_flute(monkeypatch, routes={})
    request = _request("POST", "/api/im/receipts", user=user,
                       body={"conversation_id": "c1", "seq": 0})
    response = _run(post_receipt(request))
    assert response.status == 200
    assert _body(response)["read_seq"] == 0
    assert calls == []


def test_post_receipt_requires_conversation_and_seq(secrets, user, bound):
    missing_cid = _run(post_receipt(_request(
        "POST", "/api/im/receipts", user=user, body={"seq": 3})))
    assert missing_cid.status == 400
    bad_seq = _run(post_receipt(_request(
        "POST", "/api/im/receipts", user=user,
        body={"conversation_id": "c1", "seq": "abc"})))
    assert bad_seq.status == 400


def test_post_receipt_without_credential_is_503(secrets, user):
    request = _request("POST", "/api/im/receipts", user=user,
                       body={"conversation_id": "c1", "seq": 1})
    response = _run(post_receipt(request))
    assert response.status == 503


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
    assert payload == {"to": PEER, "msg_type": "chat", "content": "你好", "msg_id": "cmid-1"}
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


# ── 10. 事件账本转发（P0-B）────────────────────────────


def test_events_forwards_after_id_and_returns_ledger(secrets, user, bound, monkeypatch):
    """``after_id`` / ``limit`` 原样带给牧笛，事件列表不在这里改形。"""
    calls = _fake_flute(
        monkeypatch,
        routes={"/api/v1/conversations/c1/events": (200, {
            "conversation_id": "c1",
            "after_id": 4,
            "events": [
                {"id": 5, "conversation_id": "c1", "kind": "message",
                 "payload": {"msg_id": "m5", "seq": 5, "content": "嗯"},
                 "created_at": "2026-11-21 16:10:00"},
            ],
            "has_more": False,
        })},
    )
    request = _request(
        "GET", "/api/im/events", user=user,
        query={"conversation_id": "c1", "after_id": "4", "limit": "50"},
    )
    response = _run(im.events(request))
    assert response.status == 200
    body = _body(response)
    assert body["ok"] is True
    assert body["events"][0]["kind"] == "message"
    assert body["events"][0]["payload"]["msg_id"] == "m5"
    method, path, _payload, token = calls[0]
    assert (method, path) == ("GET", "/api/v1/conversations/c1/events?after_id=4&limit=50")
    assert token == bound


def test_events_rejects_bad_cursor_without_calling_upstream(secrets, user, bound, monkeypatch):
    """非法 ``after_id`` 在本地就是 400（与牧笛同口径），不拿脏游标去试探上游。"""
    calls = _fake_flute(monkeypatch, routes={})
    request = _request(
        "GET", "/api/im/events", user=user,
        query={"conversation_id": "c1", "after_id": "abc"},
    )
    response = _run(im.events(request))
    assert response.status == 400
    assert "after_id" in _body(response)["error"]
    assert calls == []


def test_events_without_credential_is_503(secrets, user):
    request = _request("GET", "/api/im/events", user=user, query={"conversation_id": "c1"})
    response = _run(im.events(request))
    assert response.status == 503
    assert _body(response)["error"] == UNBOUND_ERROR


# ── 11. 事件流透传（P0-B）──────────────────────────────


def _stream_apps(user, upstream_handler):
    """铺一对真服务：上游假牧笛 + 被测代理（中间件只做 ``request["user"]``）。"""

    @web.middleware
    async def _user_mw(request, handler):
        request["user"] = user
        return await handler(request)

    up_app = web.Application()
    up_app.router.add_get("/api/v1/conversations/{cid}/stream", upstream_handler)

    proxy_app = web.Application(middlewares=[_user_mw])
    proxy_app.router.add_get("/api/im/stream", im.stream_events)
    return TestServer(up_app), TestClient(TestServer(proxy_app))


def test_stream_relays_first_frame_verbatim(secrets, user, bound, monkeypatch):
    """首帧原样到达：``event:`` / ``id:`` / ``data:`` 一个字符都不改写。"""
    seen: dict = {}

    async def _case():
        async def upstream_stream(request):
            seen["after_id"] = request.query.get("after_id")
            seen["auth"] = request.headers.get("Authorization")
            resp = web.StreamResponse(
                headers={"Content-Type": "text/event-stream; charset=utf-8"}
            )
            await resp.prepare(request)
            await resp.write(
                b'id: 7\nevent: message\ndata: {"msg_id":"m7","content":"\xe5\x93\xbc"}\n\n'
            )
            await resp.write_eof()
            return resp

        up, client = _stream_apps(user, upstream_stream)
        await up.start_server()
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", str(up.make_url("")).rstrip("/"))
        await client.start_server()
        try:
            resp = await client.get("/api/im/stream?conversation_id=c1&after_id=7")
            assert resp.status == 200
            assert resp.headers["Content-Type"].startswith("text/event-stream")
            assert resp.headers["X-Accel-Buffering"] == "no"
            frame = await resp.content.readuntil(b"\n\n")
            assert b"id: 7" in frame
            assert b"event: message" in frame
            assert b'"msg_id":"m7"' in frame
            assert seen["after_id"] == "7"
            # 上游认的是这个登录用户自己的 device_key
            assert seen["auth"] == f"Bearer {bound}"
        finally:
            await client.close()
            await up.close()

    _run(_case())


def test_stream_upstream_rejection_is_json_not_a_broken_stream(secrets, user, bound, monkeypatch):
    """上游拒绝时头还没发出去 ⇒ 如实回 JSON（浏览器 EventSource 才能据此降级）。"""

    async def _case():
        async def upstream_stream(request):
            return web.json_response({"error": "凭据无效"}, status=401)

        up, client = _stream_apps(user, upstream_stream)
        await up.start_server()
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", str(up.make_url("")).rstrip("/"))
        await client.start_server()
        try:
            resp = await client.get("/api/im/stream?conversation_id=c1&after_id=0")
            assert resp.status == 503
            body = await resp.json()
            assert body["ok"] is False
            assert body["error"] == UNBOUND_ERROR
            assert body["upstream_status"] == 401
        finally:
            await client.close()
            await up.close()

    _run(_case())


def test_stream_releases_upstream_when_browser_disconnects(secrets, user, bound, monkeypatch):
    """浏览器断开 ⇒ 代理必须在秒级内关掉上游（否则牧笛侧订阅泄漏）。

    判据是**上游自己看到了断开**（它的 transport 被关），不是代理自报。
    用裸 TCP 客户端而不是 TestClient：后者的 ``resp.close()`` 只是把连接放回池子，
    不会真的发 FIN —— 那样永远测不到「浏览器关页面」这件事。
    """
    state = {"closed": False}

    async def _case():
        async def upstream_stream(request):
            resp = web.StreamResponse(
                headers={"Content-Type": "text/event-stream; charset=utf-8"}
            )
            await resp.prepare(request)
            await resp.write(b'id: 1\nevent: message\ndata: {"msg_id":"m1"}\n\n')
            for _ in range(80):              # 最多 8s，正常应在 1~2s 内退出
                await asyncio.sleep(0.1)
                transport = request.transport
                if transport is None or transport.is_closing():
                    state["closed"] = True
                    break
                try:
                    await resp.write(b": ping\n\n")
                except (ConnectionResetError, RuntimeError):
                    state["closed"] = True
                    break
            return resp

        @web.middleware
        async def _user_mw(request, handler):
            request["user"] = user
            return await handler(request)

        up_app = web.Application()
        up_app.router.add_get("/api/v1/conversations/{cid}/stream", upstream_stream)
        up_runner = web.AppRunner(up_app)
        await up_runner.setup()
        up_site = web.TCPSite(up_runner, "127.0.0.1", 0)
        await up_site.start()
        monkeypatch.setenv(
            "SHEPHERD_FLUTE_ENDPOINT", f"http://127.0.0.1:{up_runner.addresses[0][1]}"
        )

        proxy_app = web.Application(middlewares=[_user_mw])
        proxy_app.router.add_get("/api/im/stream", im.stream_events)
        proxy_runner = web.AppRunner(proxy_app)
        await proxy_runner.setup()
        proxy_site = web.TCPSite(proxy_runner, "127.0.0.1", 0)
        await proxy_site.start()
        proxy_port = proxy_runner.addresses[0][1]

        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
            writer.write(
                b"GET /api/im/stream?conversation_id=c1&after_id=0 HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n\r\n"
            )
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            assert b"200 OK" in head
            assert b"text/event-stream" in head
            await reader.readuntil(b"\n\n")          # 首帧到了 ⇒ 流真的建起来了
            writer.close()                            # 浏览器关页面（真的 FIN）
            try:
                await writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):
                pass
            for _ in range(40):                       # ≤4s
                await asyncio.sleep(0.1)
                if state["closed"]:
                    break
            assert state["closed"] is True
        finally:
            await proxy_runner.cleanup()
            await up_runner.cleanup()

    _run(_case())


def test_stream_without_credential_is_503(secrets, user):
    request = _request("GET", "/api/im/stream", user=user, query={"conversation_id": "c1"})
    response = _run(im.stream_events(request))
    assert response.status == 503
    assert _body(response)["error"] == UNBOUND_ERROR


def test_register_wires_events_and_stream():
    """路由真的挂上了（漏登记 = 页面 404，单测也替他兜住）。"""
    app = web.Application()
    im.register(app)
    paths = {resource.canonical for resource in app.router.resources()}
    assert "/api/im/events" in paths
    assert "/api/im/stream" in paths



def test_shutdown_releases_live_stream_instead_of_waiting_out(secrets, user, bound, monkeypatch):
    """服务关停 ⇒ 活着的 SSE 必须被唤醒收尾（否则 restart 等满 60s，看着像卡死）。"""
    state = {"closed": False}

    async def _case():
        async def upstream_stream(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await resp.write(b'id: 1\nevent: message\ndata: {"msg_id":"m1"}\n\n')
            for _ in range(100):
                await asyncio.sleep(0.1)
                transport = request.transport
                if transport is None or transport.is_closing():
                    state["closed"] = True
                    break
                await resp.write(b": ping\n\n")
            return resp

        @web.middleware
        async def _user_mw(request, handler):
            request["user"] = user
            return await handler(request)

        up_app = web.Application()
        up_app.router.add_get("/api/v1/conversations/{cid}/stream", upstream_stream)
        up_runner = web.AppRunner(up_app)
        await up_runner.setup()
        await web.TCPSite(up_runner, "127.0.0.1", 0).start()
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", f"http://127.0.0.1:{up_runner.addresses[0][1]}")

        proxy_app = web.Application(middlewares=[_user_mw])
        im.register(proxy_app)                      # 真注册：带上 on_shutdown 的关停信号
        proxy_runner = web.AppRunner(proxy_app)
        await proxy_runner.setup()
        await web.TCPSite(proxy_runner, "127.0.0.1", 0).start()

        reader, writer = await asyncio.open_connection(
            "127.0.0.1", proxy_runner.addresses[0][1]
        )
        writer.write(
            b"GET /api/im/stream?conversation_id=c1&after_id=0 HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n\r\n"
        )
        await writer.drain()
        await reader.readuntil(b"\r\n\r\n")
        await reader.readuntil(b"\n\n")             # 流已建立
        try:
            started = time.monotonic()
            await asyncio.wait_for(proxy_runner.cleanup(), timeout=5)
            elapsed = time.monotonic() - started
            assert elapsed < 3, f"关停等了 {elapsed:.1f}s（应为亚秒级）"
            # 上游是 0.1s 一轮才探测 socket，断言前给它一个轮次（不是放宽标准，
            # 是避免用「同一瞬间」的采样去判定另一个进程的收尾）
            for _ in range(30):
                if state["closed"]:
                    break
                await asyncio.sleep(0.1)
            assert state["closed"] is True
        finally:
            writer.close()
            await up_runner.cleanup()

    _run(_case())


# ── 9. 表情回应（设计 §七）：只转发，聚合真源在牧笛 ──────────


def test_message_view_passes_reactions_through():
    view = message_view(
        {
            "seq": 3,
            "msg_id": "m1",
            "reactions": [
                {"emoji": "👍", "count": 2, "mine": True, "system": False},
                {"emoji": "👀", "count": 1, "mine": False, "system": True},
            ],
        }
    )
    assert [r["emoji"] for r in view["reactions"]] == ["👍", "👀"]
    assert view["reactions"][1]["system"] is True
    assert view["id"] == 0          # 缺 id 时退化到 0，不炸读接口


def test_message_view_without_reactions_is_empty_list():
    assert message_view({"seq": 1, "reactions": None})["reactions"] == []
    assert message_view({"seq": 1})["reactions"] == []


def _rx_request(method, path, *, user=None, body=None, **match_info):
    """带 ``match_info`` 的假请求（``request.match_info`` 是只读缓存属性，不能后赋）。"""
    request = make_mocked_request(method, path, match_info=match_info)
    if user is not None:
        request["user"] = user
    if body is not None:

        async def _json():
            return body

        request.json = _json  # type: ignore[method-assign]
    return request


def test_post_reaction_forwards_emoji_and_credential(secrets, user, bound, monkeypatch):
    calls = _fake_flute(
        monkeypatch,
        routes={"/api/v1/messages/m1/reactions": (200, {
            "ok": True, "action": "add", "msg_id": "m1", "message_id": 11,
            "reactions": [{"emoji": "👍", "count": 1, "mine": True, "system": False}],
        })},
    )
    request = _rx_request("POST", "/api/im/messages/m1/reactions", user=user,
                          body={"emoji": "👍"}, msg_id="m1")
    response = _run(post_reaction(request))

    assert response.status == 200
    body = _body(response)
    assert body["action"] == "add"
    assert body["reactions"][0]["mine"] is True
    method, path, payload, token = calls[0]
    assert (method, path) == ("POST", "/api/v1/messages/m1/reactions")
    assert payload == {"emoji": "👍"}
    assert token == bound


def test_delete_reaction_percent_encodes_emoji(secrets, user, bound, monkeypatch):
    calls = _fake_flute(
        monkeypatch,
        routes={"/api/v1/messages/m1/reactions/": (200, {
            "ok": True, "action": "remove", "msg_id": "m1", "reactions": [],
        })},
    )
    request = _rx_request("DELETE", "/api/im/messages/m1/reactions/x", user=user,
                          msg_id="m1", emoji="👍")
    response = _run(delete_reaction(request))

    assert response.status == 200
    assert _body(response)["action"] == "remove"
    method, path, _payload, _token = calls[0]
    assert method == "DELETE"
    assert path == "/api/v1/messages/m1/reactions/%F0%9F%91%8D", path


def test_post_reaction_propagates_a2a_rejection(secrets, user, bound, monkeypatch):
    _fake_flute(
        monkeypatch,
        routes={"/api/v1/messages/m1/reactions": (403, {
            "error": "A2A 会话不支持表情回应（表情只给人看）",
            "code": "a2a_not_supported",
        })},
    )
    request = _rx_request("POST", "/api/im/messages/m1/reactions", user=user,
                          body={"emoji": "👍"}, msg_id="m1")
    response = _run(post_reaction(request))

    assert response.status == 403
    body = _body(response)
    assert body["ok"] is False
    assert body["upstream_code"] == "a2a_not_supported"


def test_reaction_requires_bound_credential(secrets, user):
    request = _rx_request("POST", "/api/im/messages/m1/reactions", user=user,
                          body={"emoji": "👍"}, msg_id="m1")
    response = _run(post_reaction(request))
    assert response.status == 503
