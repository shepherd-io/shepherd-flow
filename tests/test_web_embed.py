"""可嵌入对话窗（P0）· 单测

覆盖卡片 §6「单测」那一行 + §验收 里能脱离网络验证的部分：

1. 令牌校验 5 例：合法 / 签名错 / 过期 / ``aud`` 错 / 缺 ``agent``
   （另加：未知租户、``alg=none``、形状不对 —— 都是同一条「一律 403」的判据）
2. 失败文案不泄露原因（响应体里没有签名 / exp / 租户 之类的细节）
3. 映射幂等：同一 ``sub`` 两次进入 ⇒ 同一个 uid；换 ``sub`` ⇒ 不同 uid；
   绑定落在 ``(workbench:<tenant>, user_id, <sub>)``，``scope=tenant``
4. 越权（白名单外的 agent）⇒ 403，且**没有**打到上游
5. 壳页：``/embed`` 200、``frame-ancestors`` 是该租户域名且不含 ``*``、不发 Set-Cookie；
   无令牌 ⇒ 403 页
6. 接口形状：session / messages / send（复用 ``message_view``、``msg_type=chat``）
7. 发送路径不吃请求里的 ``uid`` —— uid 一律由绑定推导
8. P1：壳页带租户域名（``postMessage`` 不用 ``*``）/ 令牌续期触发时机（node 跑壳页
   的纯函数区）/ 未读口径 ``last_seq - last_read_seq`` / 回执推进游标
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import time

import pytest
from aiohttp.test_utils import make_mocked_request

from shepherd.plugins.platforms.web import embed

TENANT = "acme"
SECRET = "test-secret-acme"
AGENT_HANDLE = "agent-a"
AGENT_UID = "AGENTBBBB0000001"
OTHER_AGENT_HANDLE = "agent-b"
ORIGIN = "https://workbench.acme.test"


def _run(coro):
    return asyncio.run(coro)


# ── fixtures ────────────────────────────────────────────


@pytest.fixture(autouse=True)
def embed_env(tmp_path, monkeypatch):
    """租户配置 + 身份库 + 凭据目录全部落到临时目录（不碰生产库）。"""
    monkeypatch.setenv("EMBED_TENANT_KEYS", json.dumps({TENANT: SECRET}))
    monkeypatch.setenv("EMBED_TENANT_AGENTS", json.dumps({TENANT: [AGENT_HANDLE]}))
    monkeypatch.setenv("EMBED_TENANT_ORIGINS", json.dumps({TENANT: [ORIGIN]}))
    monkeypatch.setenv("WEB_SECRETS_DIR", str(tmp_path / "secrets"))
    db = str(tmp_path / "identity.db")
    monkeypatch.setenv("EMBED_IDENTITY_DB", db)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    monkeypatch.delenv("EMBED_FLUTE_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("EMBED_FLUTE_ADMIN_TOKEN_FILE", raising=False)
    return tmp_path


def _claims(**over):
    claims = {
        "aud": "embed",
        "tenant": TENANT,
        "sub": "u_10293",
        "name": "张三",
        "agent": AGENT_HANDLE,
        "exp": int(time.time()) + 300,
    }
    claims.update(over)
    return claims


def _token(**over):
    return embed.sign_token(_claims(**over), SECRET)


def _principal(**over):
    return embed.EmbedPrincipal(
        tenant=over.get("tenant", TENANT),
        sub=over.get("sub", "u_10293"),
        display_name=over.get("name", "张三"),
        agent=over.get("agent", AGENT_HANDLE),
        exp=over.get("exp", int(time.time()) + 300),
    )


def _request(method, path, *, token=None, query=None, body=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = make_mocked_request(method, path, headers=headers)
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


def _agent_row(**over):
    row = {
        "uid": AGENT_UID,
        "handle": AGENT_HANDLE,
        "display_name": "客服小A",
        "kind": "agent",
        "agent_id": "a1",
        "online": True,
    }
    row.update(over)
    return row


def _fake_call(monkeypatch, routes):
    """替换 ``embed._call``：按路径前缀返回预先编排的 ``(status, payload)``。"""
    calls: list[tuple[str, str, dict | None, str]] = []

    async def fake(method, path, *, principal, uid, body=None):
        calls.append((method, path, body, uid))
        for prefix, payload in routes.items():
            if path.startswith(prefix):
                return payload
        return 404, {"error": "not found"}

    monkeypatch.setattr(embed, "_call", fake)
    return calls


# ── 1/2. 令牌校验 ─────────────────────────────────────


def test_token_valid_returns_principal():
    principal = embed.verify_token(_token())
    assert principal.tenant == TENANT
    assert principal.sub == "u_10293"
    assert principal.display_name == "张三"
    assert principal.agent == AGENT_HANDLE


def test_token_bad_signature_rejected():
    forged = embed.sign_token(_claims(), "not-the-tenant-secret")
    with pytest.raises(embed.EmbedAuthError) as exc:
        embed.verify_token(forged)
    assert "签名" in exc.value.reason


def test_token_expired_rejected():
    with pytest.raises(embed.EmbedAuthError) as exc:
        embed.verify_token(_token(exp=int(time.time()) - 1))
    assert "过期" in exc.value.reason


def test_token_wrong_audience_rejected():
    with pytest.raises(embed.EmbedAuthError) as exc:
        embed.verify_token(_token(aud="some-other-app"))
    assert "aud" in exc.value.reason


def test_token_missing_agent_rejected():
    with pytest.raises(embed.EmbedAuthError) as exc:
        embed.verify_token(_token(agent="  "))
    assert "agent" in exc.value.reason


def test_token_unknown_tenant_rejected():
    with pytest.raises(embed.EmbedAuthError) as exc:
        embed.verify_token(_token(tenant="ghost"))
    assert "未知租户" in exc.value.reason


def test_token_alg_none_rejected():
    import base64

    def _seg(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    forged = f"{_seg({'alg': 'none'})}.{_seg(_claims())}."
    with pytest.raises(embed.EmbedAuthError) as exc:
        embed.verify_token(forged)
    assert "HS256" in exc.value.reason


def test_token_shape_rejected():
    for bad in ("", "abc", "a.b", "a.b.c.d"):
        with pytest.raises(embed.EmbedAuthError):
            embed.verify_token(bad)


def test_generic_403_has_no_detail():
    """响应体只有一句话：不带签名/exp/租户等任何可被当成提示的细节。"""
    response = embed._forbidden()
    assert response.status == 403
    body = _body(response)
    assert body == {"ok": False, "error": embed.GENERIC_403}
    text = response.body.decode("utf-8")
    for leaked in ("exp", "签名", "tenant", "aud"):
        assert leaked not in text


# ── 3. 映射与铸 uid ───────────────────────────────────


def test_same_sub_maps_to_same_uid():
    first = embed.resolve_uid(_principal())
    second = embed.resolve_uid(_principal(name="张三丰"))   # name 可变，不影响归属
    assert first == second
    assert len(first) == 16


def test_different_sub_maps_to_different_uid():
    one = embed.resolve_uid(_principal(sub="u_1"))
    two = embed.resolve_uid(_principal(sub="u_2"))
    assert one != two


def test_same_sub_in_other_tenant_is_another_person(monkeypatch, embed_env):
    monkeypatch.setenv(
        "EMBED_TENANT_KEYS",
        json.dumps({TENANT: SECRET, "globex": "other-secret"}),
    )
    monkeypatch.setenv("EMBED_TENANT_AGENTS", json.dumps({"globex": [AGENT_HANDLE]}))
    one = embed.resolve_uid(_principal())
    two = embed.resolve_uid(_principal(tenant="globex"))
    assert one != two


def test_binding_uses_scope_tenant():
    from shepherd.identity_store import IdentityStore

    uid = embed.resolve_uid(_principal())
    with IdentityStore(os.environ["EMBED_IDENTITY_DB"]) as store:
        binding = store.lookup_binding(f"workbench:{TENANT}", "user_id", "u_10293")
        assert binding is not None
        assert binding.uid == uid
        assert binding.scope == "tenant"
        assert binding.created_by == "embed"
        identity = store.get_identity(uid)
        assert identity is not None and identity.kind == "human"


def test_name_change_only_updates_display_name():
    from shepherd.identity_store import IdentityStore

    uid = embed.resolve_uid(_principal(name="张三"))
    embed.resolve_uid(_principal(name="张三（改名）"))
    with IdentityStore(os.environ["EMBED_IDENTITY_DB"]) as store:
        identity = store.get_identity(uid)
    assert identity is not None
    assert identity.display_name == "张三（改名）"
    assert identity.handle == ""      # 展示名可变，但绝不抢全局 handle


# ── 4. 白名单 ─────────────────────────────────────────


def test_whitelist_rejects_other_agent_without_upstream():
    calls: list = []

    async def fake(method, path, *, principal, uid, body=None):   # pragma: no cover - 不该被调用
        calls.append(path)
        return 200, []

    import shepherd.plugins.platforms.web.embed as module

    original = module._call
    module._call = fake
    try:
        request = _request(
            "POST", "/embed/api/session", token=_token(agent=OTHER_AGENT_HANDLE)
        )
        response = _run(embed.post_session(request))
    finally:
        module._call = original

    assert response.status == 403
    assert calls == []                # 越权在打上游**之前**就挡住
    assert _body(response)["error"] == embed.GENERIC_403


def test_allow_all_only_when_configured(monkeypatch):
    monkeypatch.setenv("EMBED_TENANT_AGENTS", json.dumps({TENANT: "*"}))
    assert embed.agent_allowed(TENANT, "anything-goes") is True
    monkeypatch.setenv("EMBED_TENANT_AGENTS", json.dumps({TENANT: [AGENT_HANDLE]}))
    assert embed.agent_allowed(TENANT, "anything-goes") is False
    # 没配白名单 ⇒ 全拒（fail closed）
    monkeypatch.delenv("EMBED_TENANT_AGENTS")
    assert embed.agent_allowed(TENANT, AGENT_HANDLE) is False


# ── 5. 壳页 ───────────────────────────────────────────


def test_page_served_with_tenant_frame_ancestors():
    response = _run(embed.get_page(_request("GET", "/embed", query={"token": _token()})))
    assert response.status == 200
    csp = response.headers["Content-Security-Policy"]
    assert f"frame-ancestors {ORIGIN}" in csp
    assert "*" not in csp
    assert "set-cookie" not in {k.lower() for k in response.headers}
    assert "sessionStorage" in response.text          # 令牌只进 sessionStorage
    assert "<script src=" not in response.text        # 不依赖 /ui、/app 资源


def test_page_without_token_is_403_and_says_nothing():
    response = _run(embed.get_page(_request("GET", "/embed")))
    assert response.status == 403
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert "客服小A" not in response.text
    assert AGENT_UID not in response.text


def test_page_with_forged_token_is_403():
    forged = embed.sign_token(_claims(), "wrong-secret")
    response = _run(embed.get_page(_request("GET", "/embed", query={"token": forged})))
    assert response.status == 403


def test_frame_ancestors_drops_wildcard():
    import shepherd.plugins.platforms.web.embed as module

    original = module.tenants
    module.tenants = lambda: {
        TENANT: module.TenantConfig(
            tenant=TENANT, secret=SECRET, agents=(), allow_all_agents=False,
            origins=("*",),
        )
    }
    try:
        assert embed.frame_ancestors(TENANT) == "*"
    finally:
        module.tenants = original
    # 配置里写 * 时，归一化会把它丢掉 ⇒ 实际配置路径下是 'none'
    assert embed._normalize_origin("*") == ""
    assert embed.frame_ancestors("ghost") == "'none'"


# ── 6. 接口形状 ───────────────────────────────────────


def test_session_returns_conversation_and_agent(monkeypatch):
    calls = _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            "/api/v1/conversations": (
                200,
                {
                    "conversations": [
                        {
                            "conversation_id": "c-1",
                            "peer": {"uid": AGENT_UID, "handle": AGENT_HANDLE},
                            "last_seq": 7,
                            "read_seq": 3,
                            "last_message_at": "2026-11-22 10:00:00",
                        }
                    ]
                },
            ),
        },
    )
    request = _request("POST", "/embed/api/session", token=_token())
    response = _run(embed.post_session(request))
    assert response.status == 200
    body = _body(response)
    assert body["peer_uid"] == AGENT_UID
    assert body["conversation_id"] == "c-1"
    assert body["last_seq"] == 7
    assert body["agent"] == {"handle": AGENT_HANDLE, "name": "客服小A", "online": True}
    # uid 是绑定推出来的（不是请求里给的），牧笛调用用的就是这个 uid
    assert calls and calls[0][3] == embed.resolve_uid(_principal())


def test_session_without_conversation_does_not_create_one(monkeypatch):
    _fake_call(
        monkeypatch,
        {"/api/v1/agents": (200, [_agent_row()]), "/api/v1/conversations": (200, {"conversations": []})},
    )
    response = _run(embed.post_session(_request("POST", "/embed/api/session", token=_token())))
    assert response.status == 200
    body = _body(response)
    assert body["conversation_id"] == ""
    assert body["last_seq"] == 0


def test_session_unknown_agent_is_404(monkeypatch):
    _fake_call(monkeypatch, {"/api/v1/agents": (200, [])})
    response = _run(embed.post_session(_request("POST", "/embed/api/session", token=_token())))
    assert response.status == 404


def test_session_without_token_is_403(monkeypatch):
    calls = _fake_call(monkeypatch, {})
    response = _run(embed.post_session(_request("POST", "/embed/api/session")))
    assert response.status == 403
    assert calls == []


def test_messages_reuse_message_view(monkeypatch):
    _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            "/api/v1/conversations/c-1/messages": (
                200,
                {
                    "messages": [
                        {
                            "id": 11,
                            "seq": 11,
                            "msg_id": "m-11",
                            "sender_uid": AGENT_UID,
                            "sender_handle": AGENT_HANDLE,
                            "sender_kind": "agent",
                            "msg_type": "chat",
                            "content": "你好，我是客服小A",
                            "created_at": "2026-11-22 10:00:01",
                            "meta": {"attachments": [{"file_id": "f1", "name": "a.png", "evil": 1}]},
                        }
                    ],
                    "last_seq": 11,
                    "has_more": False,
                },
            ),
            "/api/v1/conversations/c-1": (
                200,
                {"conversation_id": "c-1", "peer": {"uid": AGENT_UID}},
            ),
        },
    )
    request = _request(
        "GET",
        "/embed/api/messages",
        token=_token(),
        query={"conversation_id": "c-1", "after_seq": "10"},
    )
    response = _run(embed.get_messages(request))
    assert response.status == 200
    body = _body(response)
    message = body["messages"][0]
    assert message["seq"] == 11
    assert message["content"] == "你好，我是客服小A"
    assert message["meta"]["attachments"] == [{"file_id": "f1", "name": "a.png"}]   # 白名单字段


def test_messages_reject_other_conversation(monkeypatch):
    _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            "/api/v1/conversations/c-9": (
                200,
                {"conversation_id": "c-9", "peer": {"uid": "SOMEONEELSE000001"}},
            ),
        },
    )
    request = _request(
        "GET", "/embed/api/messages", token=_token(), query={"conversation_id": "c-9"}
    )
    response = _run(embed.get_messages(request))
    assert response.status == 403


def test_messages_without_conversation_is_empty_thread(monkeypatch):
    _fake_call(monkeypatch, {"/api/v1/agents": (200, [_agent_row()])})
    response = _run(embed.get_messages(_request("GET", "/embed/api/messages", token=_token())))
    assert response.status == 200
    assert _body(response)["messages"] == []


def test_send_uses_chat_and_client_msg_id(monkeypatch):
    calls = _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            "/api/v1/messages": (
                201,
                {
                    "msg_id": "cmid-1",
                    "conversation_id": "c-1",
                    "seq": 3,
                    "created_at": "2026-11-22 10:00:02",
                    "sender_uid": "IGNOREDUID0000001",
                    "msg_type": "chat",
                    "duplicate": False,
                },
            ),
        },
    )
    request = _request(
        "POST",
        "/embed/api/send",
        token=_token(),
        body={"text": "在吗？", "client_msg_id": "cmid-1", "uid": "ATTACKER00000001"},
    )
    response = _run(embed.post_send(request))
    assert response.status == 201
    body = _body(response)
    assert body["conversation_id"] == "c-1"
    assert body["message"]["content"] == "在吗？"

    payload = calls[-1][2]
    assert payload["to"] == AGENT_UID
    assert payload["msg_type"] == "chat"
    assert payload["msg_id"] == "cmid-1"
    assert "uid" not in payload                       # 请求体里的 uid 不出现在上游
    # 发送用的 uid 由绑定推导，与请求体里的 ATTACKER… 无关
    assert calls[-1][3] == embed.resolve_uid(_principal())


def test_send_rejects_empty_text(monkeypatch):
    _fake_call(monkeypatch, {"/api/v1/agents": (200, [_agent_row()])})
    request = _request("POST", "/embed/api/send", token=_token(), body={"text": "   "})
    response = _run(embed.post_send(request))
    assert response.status == 400


def test_send_rejects_too_long(monkeypatch):
    _fake_call(monkeypatch, {"/api/v1/agents": (200, [_agent_row()])})
    request = _request(
        "POST", "/embed/api/send", token=_token(), body={"text": "x" * 20001}
    )
    response = _run(embed.post_send(request))
    assert response.status == 413


# ── 7. 凭据（嵌入用户的牧笛 device_key）───────────────


def test_credential_roundtrip_is_0600(embed_env):
    uid = embed.resolve_uid(_principal())
    embed._save_credential(TENANT, "u_10293", {"device_key": "dk_x", "uid": uid})
    path = embed.credential_path(TENANT, "u_10293")
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert embed.load_credential(TENANT, "u_10293", uid) == "dk_x"
    # 换了人（uid 不同）⇒ 不认这枚旧凭据
    assert embed.load_credential(TENANT, "u_10293", "OTHERUID00000001") == ""


def test_provision_without_admin_token_is_generic_503(monkeypatch):
    uid = embed.resolve_uid(_principal())
    with pytest.raises(embed.EmbedProvisionError) as exc:
        _run(embed.ensure_credential(_principal(), uid))
    assert "对话通道" in str(exc.value)


def test_provision_registers_human_then_issues_key(monkeypatch):
    uid = embed.resolve_uid(_principal())
    monkeypatch.setenv("EMBED_FLUTE_ADMIN_TOKEN", "admin_test")

    seen: list[tuple[str, str, dict | None, str]] = []

    async def fake_call(method, path, *, token, body=None, timeout=None):
        seen.append((method, path, body, token))
        if path == "/api/v1/accounts":
            return 201, {"uid": body["uid"], "handle": body["handle"], "kind": "human"}
        if path.endswith("/device-keys"):
            return 201, {"device_key": "dk_fresh", "key_id": "kid"}
        return 404, {}

    monkeypatch.setattr(embed, "flute_call", fake_call)
    key = _run(embed.ensure_credential(_principal(), uid))
    assert key == "dk_fresh"
    assert [path for _, path, _, _ in seen] == [
        "/api/v1/accounts",
        f"/api/v1/accounts/{uid}/device-keys",
    ]
    account_body = seen[0][2]
    assert account_body["kind"] == "human"
    assert account_body["uid"] == uid                 # 身份来自内核账本
    assert account_body["display_name"] == "张三"
    assert seen[1][2]["ttl_days"] == 0                 # 嵌入用户不跟着设备过期
    # 已经落盘，下一次不再签（只发一次明文）
    assert embed.load_credential(TENANT, "u_10293", uid) == "dk_fresh"


# ── 8. P1：令牌续期 / 未读 / 回执 ─────────────────────


def test_shell_carries_tenant_origins_and_never_targets_wildcard():
    """壳页的 ``postMessage`` 目标与 origin 白名单都来自租户配置，绝不写 ``*``。"""
    response = _run(embed.get_page(_request("GET", "/embed", query={"token": _token()})))
    page = response.text
    assert '<meta name="embed-origins" content="' + ORIGIN + '">' in page
    assert "__EMBED_ORIGINS__" not in page
    # 发消息必须写死 targetOrigin（"*" 会送到任意监听方）
    assert 'postMessage(msg, "*")' not in page
    assert "postMessage(msg, origins[i])" in page
    # 收消息先过白名单：白名单外的 origin 直接丢弃
    assert "P.originAllowed(ev.origin, origins)" in page
    assert "droppedMessages += 1" in page


def test_shell_escapes_hostile_origin(monkeypatch):
    """配置里混进引号/尖括号也只会变成一段无害文本（不破 meta、不进脚本）。"""
    import shepherd.plugins.platforms.web.embed as module

    monkeypatch.setattr(
        module,
        "tenants",
        lambda: {
            TENANT: module.TenantConfig(
                tenant=TENANT,
                secret=SECRET,
                agents=(),
                allow_all_agents=True,
                origins=('https://evil.test"><script>alert(1)</script>',),
            )
        },
    )
    page = embed._shell_html(TENANT)
    assert '<script>alert(1)</script>' not in page
    assert "&quot;&gt;&lt;script&gt;" in page


def test_shell_carries_throttle_constants():
    """两个节流常量来自 Python 常量（单一真源），壳页里没有占位符。"""
    page = embed._shell_html(TENANT)
    assert "__NEED_TOKEN_LEAD_MS__" not in page
    assert "__RESIZE_MIN_INTERVAL_MS__" not in page
    assert f"NEED_TOKEN_LEAD_MS = {embed.NEED_TOKEN_LEAD_SECONDS * 1000};" in page
    assert f"RESIZE_MIN_INTERVAL_MS = {embed.RESIZE_MIN_INTERVAL_MS};" in page


def _node_pure_functions() -> dict:
    """在 node 里跑壳页的「纯函数区」，把判据结果带回来（没有 node ⇒ 跳过）。

    纯函数区不碰 DOM，所以只需给 ``window`` 一个 ``atob`` 就能跑；这样 origin 校验与
    need-token 时机是**真的被执行过**，而不是只在 Python 里断言字符串出现。
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过壳页纯函数的执行级验证")
    node = str(node)

    page = embed._shell_html(TENANT)
    block = re.findall(r"<script>(.*?)</script>", page, re.S)[0]
    token = _token(exp=1795320000)
    harness = f"""
const vm = require("vm");
const sandbox = {{window: {{atob: (value) => Buffer.from(value, "base64").toString("binary")}}}};
vm.runInNewContext({json.dumps(block)}, sandbox);
const P = sandbox.window.__embedPure;
const token = {json.dumps(token)};
const out = {{
  lead: P.NEED_TOKEN_LEAD_MS,
  resize: P.RESIZE_MIN_INTERVAL_MS,
  gap: P.NEED_TOKEN_MIN_GAP_MS,
  exp: P.tokenExp(token),
  expBad: P.tokenExp("not-a-jwt"),
  allowExact: P.originAllowed({json.dumps(ORIGIN)}, [{json.dumps(ORIGIN)}]),
  denyOther: P.originAllowed("https://evil.test", [{json.dumps(ORIGIN)}]),
  denyPrefix: P.originAllowed({json.dumps(ORIGIN + ".evil.test")}, [{json.dumps(ORIGIN)}]),
  denySlash: P.originAllowed({json.dumps(ORIGIN + "/")}, [{json.dumps(ORIGIN)}]),
  denyEmpty: P.originAllowed("", [{json.dumps(ORIGIN)}]),
  denyNoList: P.originAllowed({json.dumps(ORIGIN)}, []),
  delayAt60: P.needTokenDelayMs(1000, 1000 * 1000 - P.NEED_TOKEN_LEAD_MS),
  delayAt61: P.needTokenDelayMs(1000, 1000 * 1000 - P.NEED_TOKEN_LEAD_MS - 1000),
  delayFar: P.needTokenDelayMs(1600, 1000 * 1000),
  delayUnknown: P.needTokenDelayMs(0, 0),
  waitFirst: P.resizeWaitMs(1000, 1000),
  waitWithin: P.resizeWaitMs(1000, 1100),
  waitAfter: P.resizeWaitMs(1000, 1300)
}};
console.log(JSON.stringify(out));
"""
    result = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_shell_pure_origin_gate_rejects_foreign_origins():
    data = _node_pure_functions()
    assert data["allowExact"] is True
    assert data["denyOther"] is False          # 别的站点
    assert data["denyPrefix"] is False         # 前缀相同的伪造域名
    assert data["denySlash"] is False          # 带尾斜杠不算同一个 origin
    assert data["denyEmpty"] is False
    assert data["denyNoList"] is False         # 没配白名单 ⇒ 全拒（fail closed）


def test_shell_pure_need_token_timing():
    data = _node_pure_functions()
    assert data["lead"] == 60_000              # exp 前 60 秒
    assert data["exp"] == 1795320000           # 壳页自己解得出 exp
    assert data["expBad"] == 0                 # 解不出 ⇒ 不排期
    assert data["delayAt60"] == 0              # 正好在窗口边缘：立刻要
    assert data["delayAt61"] == 1000           # 还有 61 秒：1 秒后要
    assert data["delayFar"] == 600_000 - 60_000
    assert data["delayUnknown"] == -1


def test_shell_pure_resize_throttle_is_under_six_per_second():
    data = _node_pure_functions()
    assert data["resize"] >= 200               # 验收：节流 ≥ 200ms
    assert math.floor(1000 / data["resize"]) + 1 <= 6   # 1 秒最多 5 次
    assert data["waitFirst"] == data["resize"]
    assert data["waitWithin"] == data["resize"] - 100
    assert data["waitAfter"] == 0


def test_unread_is_last_seq_minus_read_seq():
    assert embed.unread_of({"last_seq": 7, "read_seq": 3}) == 4
    assert embed.unread_of({"last_seq": 3, "read_seq": 5}) == 0        # 游标超前 ⇒ 0，不出现负数
    assert embed.unread_of({"last_seq": 7, "read_seq": 3, "unread_count": 2}) == 2
    assert embed.unread_of({"last_seq": 7}) == 7                       # 从没读过
    assert embed.unread_of(None) == 0
    assert embed.unread_of({"last_seq": "7", "read_seq": "3"}) == 4    # 上游给字符串也认
    assert embed.last_read_seq_of({"read_seq": -2}) == 0


def test_session_reports_unread(monkeypatch):
    _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            "/api/v1/conversations": (
                200,
                {
                    "conversations": [
                        {
                            "conversation_id": "c-1",
                            "peer": {"uid": AGENT_UID},
                            "last_seq": 7,
                            "read_seq": 4,
                        }
                    ]
                },
            ),
        },
    )
    response = _run(embed.post_session(_request("POST", "/embed/api/session", token=_token())))
    body = _body(response)
    assert body["last_read_seq"] == 4
    assert body["unread"] == 3


def test_messages_reports_unread_and_last_read_seq(monkeypatch):
    _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            "/api/v1/conversations/c-1/messages": (
                200,
                {
                    "messages": [
                        {"id": 8, "seq": 8, "sender_uid": AGENT_UID, "content": "在吗"},
                    ],
                    "last_seq": 8,
                    "after_seq": 7,
                    "has_more": False,
                },
            ),
            "/api/v1/conversations/c-1": (
                200,
                {
                    "conversation_id": "c-1",
                    "peer": {"uid": AGENT_UID},
                    "last_seq": 8,
                    "read_seq": 6,
                    "unread_count": 2,
                },
            ),
        },
    )
    request = _request(
        "GET",
        "/embed/api/messages",
        token=_token(),
        query={"conversation_id": "c-1", "after_seq": "7"},
    )
    body = _body(_run(embed.get_messages(request)))
    assert body["unread"] == 2
    assert body["last_read_seq"] == 6


def test_messages_before_seq_returns_latest_page(monkeypatch):
    calls = _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            "/api/v1/conversations/c-1/messages": (
                200,
                {
                    "messages": [{"id": 99, "seq": 99, "sender_uid": AGENT_UID, "content": "最新一条"}],
                    "last_seq": 100,
                    "before_seq": 101,
                    "has_more": True,
                },
            ),
            "/api/v1/conversations/c-1": (
                200,
                {"conversation_id": "c-1", "peer": {"uid": AGENT_UID}, "last_seq": 100, "read_seq": 97},
            ),
        },
    )
    request = _request(
        "GET",
        "/embed/api/messages",
        token=_token(),
        query={"conversation_id": "c-1", "before_seq": "101", "limit": "20"},
    )
    body = _body(_run(embed.get_messages(request)))
    assert body["messages"][0]["content"] == "最新一条"
    assert body["before_seq"] == 101
    assert body["unread"] == 3
    upstream = [path for _, path, _, _ in calls if "/messages" in path][-1]
    assert "before_seq=101" in upstream and "after_seq" not in upstream


def test_messages_rejects_both_cursors(monkeypatch):
    _fake_call(monkeypatch, {"/api/v1/agents": (200, [_agent_row()])})
    request = _request(
        "GET",
        "/embed/api/messages",
        token=_token(),
        query={"conversation_id": "c-1", "after_seq": "1", "before_seq": "5"},
    )
    response = _run(embed.get_messages(request))
    assert response.status == 400


def test_receipt_advances_read_cursor(monkeypatch):
    calls = _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            "/api/v1/conversations/c-1/receipts": (200, {"read_seq": 11, "delivered_seq": 11}),
            "/api/v1/conversations/c-1": (
                200,
                {"conversation_id": "c-1", "peer": {"uid": AGENT_UID}, "last_seq": 11, "read_seq": 8},
            ),
        },
    )
    request = _request(
        "POST",
        "/embed/api/receipts",
        token=_token(),
        body={"conversation_id": "c-1", "seq": 11},
    )
    body = _body(_run(embed.post_receipt(request)))
    assert body["read_seq"] == 11
    assert body["unread"] == 0
    upstream = [call for call in calls if call[1].endswith("/receipts")][-1]
    assert upstream[0] == "POST"
    assert upstream[2] == {"seq": 11, "state": "read"}      # 只写 read，没有别的语义


def test_receipt_rejects_foreign_conversation(monkeypatch):
    calls = _fake_call(
        monkeypatch,
        {
            "/api/v1/agents": (200, [_agent_row()]),
            "/api/v1/conversations/c-9": (
                200,
                {"conversation_id": "c-9", "peer": {"uid": "SOMEONEELSE000001"}, "last_seq": 3},
            ),
        },
    )
    request = _request(
        "POST",
        "/embed/api/receipts",
        token=_token(),
        body={"conversation_id": "c-9", "seq": 3},
    )
    response = _run(embed.post_receipt(request))
    assert response.status == 403
    assert not [call for call in calls if call[1].endswith("/receipts")]


def test_receipt_requires_positive_seq(monkeypatch):
    calls = _fake_call(monkeypatch, {"/api/v1/agents": (200, [_agent_row()])})
    for seq in (0, -1, "abc"):
        request = _request(
            "POST",
            "/embed/api/receipts",
            token=_token(),
            body={"conversation_id": "c-1", "seq": seq},
        )
        response = _run(embed.post_receipt(request))
        assert response.status == 400
    # 参数不合规：**没有**转发到回执接口（只做了身份/目录解析）
    assert not [call for call in calls if call[1].endswith("/receipts")]


def test_receipt_without_token_is_403(monkeypatch):
    calls = _fake_call(monkeypatch, {})
    request = _request("POST", "/embed/api/receipts", body={"conversation_id": "c-1", "seq": 1})
    response = _run(embed.post_receipt(request))
    assert response.status == 403
    assert calls == []
